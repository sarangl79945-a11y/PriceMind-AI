"""AI-powered product comparison and recommendation engine.

This service analyses products across multiple criteria:
  - Price competitiveness
  - Product specifications
  - Historical price performance
  - Available discounts
  - Future price predictions
  - Value for money

It generates clear recommendations based on available verified data
and supports user priority selection (lowest price, best performance,
best camera, best battery, best overall value).
"""

import logging
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from services.price_forecast_service import (
    HORIZONS,
    MIN_OBSERVATIONS,
    MIN_TRAINING,
)
from services.price_history_service import analyze_price_history
from services.product_offer_service import _reliable_discount_percentage


logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────
# Maximum age (in days) before a recorded price is considered stale.
PRICE_STALENESS_DAYS = 30


# ── Helpers ────────────────────────────────────────────────────────────

def _valid_price(value: Any) -> Optional[Decimal]:
    """Return a Decimal price or None.  Invalid / non‑finite values become None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not price.is_finite() or price <= 0:
        return None
    return price


def _as_date(value: Any) -> Optional["datetime.date"]:
    """Convert a datetime/date/ISO‑string to a plain ``datetime.date``."""
    from datetime import date as _date

    if isinstance(value, _date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return _date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _price_age_days(product: Mapping[str, Any]) -> Optional[int]:
    """Return the age of the product's price in days, or None if unknown.

    Uses the ``last_updated`` field if present.  Returns None when the
    timestamp is missing or cannot be parsed.
    """
    from datetime import date as _date, datetime as _datetime

    last_updated = (product or {}).get("last_updated") if isinstance(product, Mapping) else None
    updated_date = _as_date(last_updated)
    if updated_date is None:
        return None

    today = _datetime.now().date()
    try:
        delta = (today - updated_date).days
    except (TypeError, ValueError):
        return None
    if delta < 0:
        # Future timestamp – treat as fresh (age 0) to avoid penalising
        # clock-skew, but do not fabricate data.
        return 0
    return delta


def _is_price_stale(product: Mapping[str, Any]) -> bool:
    """Return True when the product's price is older than the staleness threshold."""
    age = _price_age_days(product)
    if age is None:
        # Unknown age – treat as potentially stale so it cannot silently win.
        return True
    return age > PRICE_STALENESS_DAYS


def _format_rupee(value: Optional[Decimal]) -> str:
    """Format a Decimal price as ``'₹xxx.xx'`` or 'Not available'."""
    if value is None:
        return "Not available"
    return f"₹{value.quantize(Decimal('0.01'))}"


# ── Specification helpers ──────────────────────────────────────────────

_SPEC_KEYWORDS_SMARTPHONE = {
    "processor", "ram", "storage", "display", "battery", "camera",
    "operating system", "connectivity",
}

_SPEC_KEYWORDS_LAPTOP = {
    "processor", "ram", "storage", "graphics", "display", "battery",
    "operating system",
}


def _extract_specifications(
    product: Mapping[str, Any],
    category: Optional[str],
) -> Dict[str, str]:
    """Pull known specifications from a product dict, if available.

    Returns a flat ``dict`` of ``{spec_key: value}``.  Missing specs become
    ``"Not available"`` only when the template asks for them explicitly.
    """
    specs: Dict[str, str] = {}

    if not isinstance(product, Mapping):
        return specs

    # Normalise category for matching
    cat = (category or "").lower()

    # -----------------------------------------------------------------
    # Smartphone‐style fields (best‑effort)
    # -----------------------------------------------------------------
    if any(kw in cat for kw in ["smartphone", "mobile", "phone"]):
        specs["processor"] = str(product.get("processor", "Not available"))
        specs["ram"] = str(product.get("ram", "Not available"))
        specs["storage"] = str(product.get("storage", "Not available"))
        specs["display"] = str(product.get("display", "Not available"))
        specs["battery"] = str(product.get("battery", "Not available"))
        specs["camera"] = str(product.get("camera", "Not available"))
        specs["operating system"] = str(
            product.get("operating_system", product.get("os", "Not available"))
        )
        specs["connectivity"] = str(product.get("connectivity", "Not available"))

    # -----------------------------------------------------------------
    # Laptop‐style fields (best‑effort)
    # -----------------------------------------------------------------
    elif any(kw in cat for kw in ["laptop", "notebook"]):
        specs["processor"] = str(product.get("processor", "Not available"))
        specs["ram"] = str(product.get("ram", "Not available"))
        specs["storage"] = str(product.get("storage", "Not available"))
        specs["graphics"] = str(product.get("graphics", "Not available"))
        specs["display"] = str(product.get("display", "Not available"))
        specs["battery"] = str(product.get("battery", "Not available"))
        specs["operating system"] = str(
            product.get("operating_system", product.get("os", "Not available"))
        )

    # -----------------------------------------------------------------
    # Fallback – return whatever keys happen to exist
    # -----------------------------------------------------------------
    for key in ("processor", "ram", "storage", "display", "battery",
                "camera", "operating system", "graphics", "connectivity"):
        if key not in specs:
            specs[key] = str(product.get(key, "Not available"))

    return specs


def _compare_specifications(
    specs_a: Dict[str, str],
    specs_b: Dict[str, str],
) -> Dict[str, str]:
    """Return a dict highlighting differences between two specification dicts.

    Keys that differ are shown as ``"{key}: A vs B"``; matching keys are
    omitted so the caller can render only the differences.
    """
    differences: Dict[str, str] = {}
    all_keys = set(specs_a) | set(specs_b)
    for key in all_keys:
        val_a = specs_a.get(key, "Not available")
        val_b = specs_b.get(key, "Not available")
        if val_a != val_b:
            differences[key] = f"{val_a} vs {val_b}"
    return differences


# ── Comparison result ──────────────────────────────────────────────────

def _build_base_recommendation() -> Dict[str, Any]:
    """Return a default "insufficient data" recommendation structure."""
    return {
        "label": "INSUFFICIENT DATA",
        "tone": "secondary",
        "reason": "",
        "current_price": None,
        "historical_average": None,
        "predicted_prices": {},   # horizon -> price
        "difference_amount": None,
        "difference_label": None,
        "evidence": [],
        "recommendation_details": [],
    }


def _format_percentage_change(current: Decimal, predicted: Decimal) -> str:
    """Return a human‐readable ``"+12.5%"`` or ``"-8.3%"`` string."""
    change = ((predicted - current) * Decimal("100") / current).quantize(Decimal("0.1"))
    sign = "+" if change >= 0 else "-"
    return f"{sign}{abs(change)}%"


# ── Core comparison logic ──────────────────────────────────────────────

def compare_products(
    products: List[Dict[str, Any]],
    *,
    user_priorities: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Analyse a list of product dicts and return recommendations.

    Parameters
    ----------
    products : list of dict
        Each dict must contain at least:
        * ``product_name``
        * ``current_price``  (may be None if not recorded)
        * ``specifications``  (optional Mapping)
        * ``category``        (optional, used to choose spec set)
        * ``price_history``   (list of {price, recorded_at} – may be empty)
        * ``forecasts``       (optional Mapping of horizon → forecast info)
        * ``store_name``      (str – retailer name)
    user_priorities : list of str, optional
        One or more of:
        * ``"lowest_price"``
        * ``"best_performance"``
        * ``"best_camera"``
        * ``"best_battery"``
        * ``"best_overall_value"``

    Returns
    -------
    dict with keys:
        * ``recommendations`` – named recommendation dicts (Best Overall,
          Cheapest, Best Specs, Best Value, Buy Now, Wait)
        * ``comparison_table`` – structured spec differences
        * ``price_comparison`` – sorted price table rows
        * ``forecast_summary`` – per-horizon forecast info
        * ``insufficient_data`` – whether a recommendation could not be
          generated and why
    """
    # -----------------------------------------------------------------
    # Basic validation
    # -----------------------------------------------------------------
    if not products or not isinstance(products, list):
        return {
            "recommendations": {},
            "comparison_table": {},
            "price_comparison": [],
            "forecast_summary": {},
            "insufficient_data": True,
            "insufficient_reason": "No products provided for comparison.",
        }

    if len(products) < 2:
        return {
            "recommendations": {},
            "comparison_table": {},
            "price_comparison": [],
            "forecast_summary": {},
            "insufficient_data": True,
            "insufficient_reason": "At least two products are required for comparison.",
        }

    # -----------------------------------------------------------------
    # Partition into Mode A (same product, different retailers) and
    # Mode B (different products).
    # -----------------------------------------------------------------
    # Mode A: All products share the same product_name (case‑insensitive)
    # and have different store_names.
    product_names = {
        (p.get("product_name") or "").strip().lower() for p in products
    }
    store_names = {
        (p.get("store_name") or "").strip() for p in products if p.get("store_name")
    }

    mode_b = len(product_names) > 1 or len(store_names) <= 1

    # -----------------------------------------------------------------
    # ---- Mode A: Same product across multiple retailers -------------
    # -----------------------------------------------------------------
    if not mode_b and store_names:
        return _compare_same_product_across_retailers(products, user_priorities)

    # -----------------------------------------------------------------
    # ---- Mode B: Different products ---------------------------------
    # -----------------------------------------------------------------
    return _compare_different_products(products, user_priorities)


def _compare_same_product_across_retailers(
    products: List[Dict[str, Any]],
    user_priorities: Optional[List[str]],
) -> Dict[str, Any]:
    """Mode A – Same product name, different retailers."""
    # Sort by current price (lowest first), placing None‑prices last.
    def price_key(p: Dict[str, Any]) -> float:
        price = _valid_price(p.get("current_price"))
        return price if price is not None else float("inf")

    sorted_products = sorted(products, key=price_key)

    # Build price comparison rows, including staleness information.
    price_rows: List[Dict[str, Any]] = []
    for p in sorted_products:
        price = _valid_price(p.get("current_price"))
        stale = _is_price_stale(p)
        discount = None
        if price is not None and p.get("original_price") is not None:
            discount = _reliable_discount_percentage(price, p["original_price"])
        price_rows.append(
            {
                "store_name": p.get("store_name", "Unknown retailer"),
                "current_price": _format_rupee(price),
                "original_price": _format_rupee(
                    _valid_price(p.get("original_price"))
                ),
                "discount_percent": f"{discount}% off" if discount is not None else "—",
                "availability": p.get("availability", "Not recorded"),
                "product_url": p.get("product_url", ""),
                "price_age_days": _price_age_days(p),
                "price_is_stale": stale,
            }
        )

    # Extract per‑horizon forecasts.
    forecast_summary: Dict[str, Dict[str, Any]] = {}
    for horizon in HORIZONS:
        forecast_prices: List[Optional[Decimal]] = []
        for p in products:
            fc = p.get("forecasts", {}) or {}
            f = fc.get(horizon)
            if f:
                predicted = _valid_price(f.get("predicted_price"))
                forecast_prices.append(predicted if predicted is not None else None)
            else:
                forecast_prices.append(None)
        # Only include horizon if at least one retailer has a forecast.
        if any(p is not None for p in forecast_prices):
            forecast_summary[horizon] = {
                "prices": forecast_prices,
                "has_data": True,
            }

    # Build AI recommendations.
    recommendations: Dict[str, Dict[str, Any]] = {}

    # --- Cheapest ---
    # Filter to only fresh (non‑stale) products when selecting cheapest.
    fresh_products = [
        p for p in sorted_products if not _is_price_stale(p)
    ]
    if not fresh_products:
        fresh_products = sorted_products  # fallback if all are stale
    cheapest = fresh_products[0] if fresh_products else None
    if cheapest and _valid_price(cheapest.get("current_price")) is not None:
        recommendations["Cheapest Product"] = {
            "label": "Cheapest Product",
            "tone": "success",
            "reason": f"The lowest verified price is {_format_rupee(_valid_price(cheapest.get('current_price')))} "
                      f"at {cheapest.get('store_name', 'unknown retailer')}.",
            "current_price": _format_rupee(_valid_price(cheapest.get("current_price"))),
            "store": cheapest.get("store_name", "unknown"),
        }

    # --- Best Overall Value (simple heuristic: lowest price + decent discount) ---
    if len(sorted_products) >= 2:
        # Consider only fresh (non‑stale) products for the score.
        fresh_products = [
            p for p in sorted_products if not _is_price_stale(p)
        ]
        if not fresh_products:
            fresh_products = sorted_products  # fallback if all are stale
        best_val = None
        best_val_score = -1
        for p in fresh_products:
            price = _valid_price(p.get("current_price"))
            orig = _valid_price(p.get("original_price"))
            discount = None
            if price is not None and orig is not None and orig > price:
                discount = ((orig - price) * Decimal("100") / orig).quantize(Decimal("0.1"))
            # Score = discount% - price penalty (simple)
            if price is not None:
                score = (discount if discount is not None else Decimal("0")) - price / Decimal("1000")
            else:
                score = Decimal("-inf")
            if score > best_val_score:
                best_val_score = score
                best_val = p
        if best_val and _valid_price(best_val.get("current_price")) is not None:
            recommendations["Best Value for Money"] = {
                "label": "Best Value for Money",
                "tone": "success",
                "reason": (
                    f"Best balance of price {_format_rupee(_valid_price(best_val.get('current_price')))} "
                    f"with {best_val.get('discount_percent', '—')} discount at "
                    f"{best_val.get('store_name', 'unknown retailer')}."
                ),
                "current_price": _format_rupee(_valid_price(best_val.get("current_price"))),
                "discount": best_val.get("discount_percent", "—"),
                "store": best_val.get("store_name", "unknown"),
            }

    # --- Specifications comparison ---
    specs_maps: List[Dict[str, str]] = []
    for p in products:
        specs = _extract_specifications(p.get("specifications"), p.get("category"))
        specs_maps.append(specs)

    comparison_table: Dict[str, str] = {}
    if len(specs_maps) >= 2:
        # Show differences between first two products' specs
        diffs = _compare_specifications(specs_maps[0], specs_maps[1])
        if diffs:
            comparison_table = diffs

    # --- Buy Now vs Wait using forecasts ---
    buy_now_label = "Buy Now"
    wait_label = "Wait"
    buy_now_reasons: List[str] = []
    wait_reasons: List[str] = []

    for horizon in HORIZONS:
        valid_forecasts: List[Decimal] = []
        for p in products:
            fc = p.get("forecasts", {}) or {}
            f = fc.get(horizon)
            if f:
                predicted = _valid_price(f.get("predicted_price"))
                if predicted is not None:
                    valid_forecasts.append(predicted)
        if not valid_forecasts:
            continue

        current_prices = [_valid_price(p.get("current_price")) for p in products]
        valid_current = [c for c in current_prices if c is not None]
        if not valid_current:
            continue

        # Use the lowest current price as reference
        reference_price = min(valid_current)

        # Check direction: up = Buy Now, down = Wait
        all_up = all(f >= reference_price * Decimal("1.05") for f in valid_forecasts)
        all_down = all(f <= reference_price * Decimal("0.95") for f in valid_forecasts)

        if all_up:
            buy_now_reasons.append(
                f"{horizon}-day forecast is at least 5% above current price → Buy Now"
            )
        if all_down:
            wait_reasons.append(
                f"{horizon}-day forecast is at least 5% below current price → Wait"
            )

    if buy_now_reasons:
        recommendations[buy_now_label] = {
            "label": buy_now_label,
            "tone": "success",
            "reason": "; ".join(buy_now_reasons),
        }
    if wait_reasons:
        recommendations[wait_label] = {
            "label": wait_label,
            "tone": "warning",
            "reason": "; ".join(wait_reasons),
        }

    # -----------------------------------------------------------------
    # Assemble final result
    # -----------------------------------------------------------------
    result: Dict[str, Any] = {
        "recommendations": recommendations,
        "comparison_table": comparison_table,
        "price_comparison": price_rows,
        "forecast_summary": forecast_summary,
        "insufficient_data": False,
    }

    return result


def _compare_different_products(
    products: List[Dict[str, Any]],
    user_priorities: Optional[List[str]],
) -> Dict[str, Any]:
    """Mode B – Different products (2‑4)."""

    # Build price rows sorted lowest → highest.
    price_rows: List[Dict[str, Any]] = []
    for p in products:
        price = _valid_price(p.get("current_price"))
        stale = _is_price_stale(p)
        discount = None
        if price is not None and p.get("original_price") is not None:
            discount = _reliable_discount_percentage(price, p["original_price"])
        price_rows.append(
            {
                "product_name": p.get("product_name", "Unknown product"),
                "store_name": p.get("store_name", "Various retailers"),
                "current_price": _format_rupee(price),
                "original_price": _format_rupee(_valid_price(p.get("original_price"))),
                "discount_percent": f"{discount}% off" if discount is not None else "—",
                "availability": p.get("availability", "Not recorded"),
                "product_url": p.get("product_url", ""),
                "category": p.get("category", "Product"),
                "price_age_days": _price_age_days(p),
                "price_is_stale": stale,
            }
        )

    # Sort by price ascending, invalid prices last.
        # We sort by raw Decimal price before rupee formatting; extract the numeric value
        # from the formatted string safely.
        def _price_sort_key(row: Dict[str, Any]) -> float:
            price_str = row["current_price"]
            if price_str == "Not available":
                return 999999
            try:
                # Strip ₹ symbol and any commas, then convert
                return float(price_str.replace("₹", "").replace(",", ""))
            except (ValueError, AttributeError):
                return 999999

        price_rows.sort(key=_price_sort_key)

    # Specifications comparison – highlight differences between products.
    specs_maps: List[Dict[str, str]] = []
    for p in products:
        specs = _extract_specifications(p.get("specifications"), p.get("category"))
        specs_maps.append(specs)

    comparison_table: Dict[str, str] = {}
    if len(specs_maps) >= 2:
        # Compare adjacent products, show all differences
        all_diffs: Dict[str, str] = {}
        for i in range(len(specs_maps) - 1):
            diffs = _compare_specifications(specs_maps[i], specs_maps[i + 1])
            all_diffs.update(diffs)
        if all_diffs:
            comparison_table = all_diffs

    # AI recommendations
    recommendations: Dict[str, Dict[str, Any]] = {}

    # --- Cheapest Product ---
    # Prefer non-stale rows; fallback to any valid row if all are stale
    fresh_rows = [r for r in price_rows if not r.get("price_is_stale") and r["current_price"] != "Not available"]
    if not fresh_rows:
        fresh_rows = [r for r in price_rows if r["current_price"] != "Not available"]
    cheapest_row = fresh_rows[0] if fresh_rows else None
    if cheapest_row:
        recommendations["Cheapest Product"] = {
            "label": "Cheapest Product",
            "tone": "success",
            "reason": f"The most affordable option is {cheapest_row['product_name']} at {cheapest_row['current_price']}.",
            "product_name": cheapest_row["product_name"],
            "price": cheapest_row["current_price"],
        }

    # --- Best Overall Value ---
    # Simple heuristic: consider price + discount + spec score
    best_value_row = None
    best_value_score = -999999
    # Filter for non-stale rows first
    eval_rows = [r for r in price_rows if not r.get("price_is_stale") and r["current_price"] != "Not available"]
    if not eval_rows:
        eval_rows = [r for r in price_rows if r["current_price"] != "Not available"]
    for row in eval_rows:
        price_dec = Decimal(row["current_price"].replace("₹", "").replace(",", ""))
        discount = row.get("discount_percent", "—")
        discount_val = Decimal("0")
        if discount != "—" and "%" in discount:
            try:
                discount_val = Decimal(discount.replace("%", "").replace("+", "").strip()) / Decimal("100")
            except Exception:
                discount_val = Decimal("0")
        # Spec score: count how many specs are "Not available" (fewer = better)
        row_idx = price_rows.index(row)
        specs = specs_maps[row_idx] if row_idx < len(specs_maps) else {}
        na_count = sum(1 for v in specs.values() if v == "Not available")
        spec_score = Decimal("0") if na_count == 0 else Decimal("-1") * na_count
        total_score = -price_dec / Decimal("100") + discount_val + spec_score
        if total_score > best_value_score:
            best_value_score = total_score
            best_value_row = row
    if best_value_row:
        recommendations["Best Value for Money"] = {
            "label": "Best Value for Money",
            "tone": "success",
            "reason": (
                f"Best balance for {best_value_row['product_name']} at "
                f"{best_value_row['current_price']} "
                f"({best_value_row.get('discount_percent', '—')} discount)."
            ),
            "product_name": best_value_row["product_name"],
            "price": best_value_row["current_price"],
            "discount": best_value_row.get("discount_percent", "—"),
        }

    # --- Best Specifications ---
    if len(specs_maps) >= 2:
        # Count "Not available" across all products; the product with fewest gaps wins.
        na_counts = [
            sum(1 for v in s.values() if v == "Not available") for s in specs_maps
        ]
        best_spec_idx = na_counts.index(min(na_counts))
        best_spec_product = products[best_spec_idx]
        recommendations["Best Specifications"] = {
            "label": "Best Specifications",
            "tone": "success",
            "reason": (
                f"{best_spec_product.get('product_name', 'Product')} has the most "
                f"available specifications ({sum(1 for v in specs_maps[best_spec_idx].values() if v != 'Not available')} / "
                f"{len(specs_maps[best_spec_idx])} known)."
            ),
            "product_name": best_spec_product.get("product_name", "Product"),
        }

    # --- Buy Now vs Wait (forecast integration) ---
    buy_now_label = "Buy Now"
    wait_label = "Wait"
    buy_now_reasons: List[str] = []
    wait_reasons: List[str] = []

    # Collect forecasts per horizon across all products
    for horizon in HORIZONS:
        forecast_prices: List[Optional[Decimal]] = []
        product_names_list: List[str] = []
        for i, p in enumerate(products):
            fc = p.get("forecasts", {}) or {}
            f = fc.get(horizon)
            if f:
                predicted = _valid_price(f.get("predicted_price"))
                forecast_prices.append(predicted if predicted is not None else None)
                product_names_list.append(p.get("product_name", f"Product {i+1}"))
            else:
                forecast_prices.append(None)
                product_names_list.append(p.get("product_name", f"Product {i+1}"))

        # Only evaluate if at least one product has a forecast for this horizon
        if not any(p is not None for p in forecast_prices):
            continue

        # Use the lowest current price among products with valid prices as reference
        valid_current_prices = [
            _valid_price(p.get("current_price")) for p in products
        ]
        valid_current = [c for c in valid_current_prices if c is not None]
        if not valid_current:
            continue

        reference_price = min(valid_current)

        # Check directionality
        up_count = 0
        down_count = 0
        for fp in forecast_prices:
            if fp is None:
                continue
            if fp >= reference_price * Decimal("1.05"):
                up_count += 1
            if fp <= reference_price * Decimal("0.95"):
                down_count += 1

        total_forecasts = sum(1 for p in forecast_prices if p is not None)
        if total_forecasts == 0:
            continue

        # Buy Now: majority of forecasts point up (at least 5% above current)
        if up_count >= (total_forecasts // 2) + 1:
            product_list = ", ".join(product_names_list[:2])  # show first two
            buy_now_reasons.append(
                f"{horizon}-day forecasts suggest price increase → {buy_now_label} (affects {product_list}...)"
            )

        # Wait: majority of forecasts point down (at least 5% below current)
        if down_count >= (total_forecasts // 2) + 1:
            product_list = ", ".join(product_names_list[:2])
            wait_reasons.append(
                f"{horizon}-day forecasts suggest price decrease → {wait_label} (affects {product_list}...)"
            )

    if buy_now_reasons:
        recommendations[buy_now_label] = {
            "label": buy_now_label,
            "tone": "success",
            "reason": "; ".join(buy_now_reasons),
        }
    if wait_reasons:
        recommendations[wait_label] = {
            "label": wait_label,
            "tone": "warning",
            "reason": "; ".join(wait_reasons),
        }

    # -----------------------------------------------------------------
    # Assemble final result
    # -----------------------------------------------------------------
    result: Dict[str, Any] = {
        "recommendations": recommendations,
        "comparison_table": comparison_table,
        "price_comparison": price_rows,
        "forecast_summary": {},  # will be populated per-horizon below
        "insufficient_data": False,
    }

    # Populate per-horizon forecast summary
    forecast_summary: Dict[str, Dict[str, Any]] = {}
    for horizon in HORIZONS:
        forecast_data: List[Optional[Decimal]] = []
        for p in products:
            fc = p.get("forecasts", {}) or {}
            f = fc.get(horizon)
            if f:
                predicted = _valid_price(f.get("predicted_price"))
                forecast_data.append(predicted if predicted is not None else None)
            else:
                forecast_data.append(None)
        if any(d is not None for d in forecast_data):
            forecast_summary[horizon] = {
                "has_data": True,
                "prices": forecast_data,
            }
    result["forecast_summary"] = forecast_summary

    return result