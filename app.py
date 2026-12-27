
import os
import re
import time
import logging
import json
import hmac
import secrets
from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps
from threading import Lock
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from database import get_db_connection
from services.datablue_service import DataBlueService
from services.google_search_service import GoogleSearchConfigurationError, GoogleSearchError, GoogleSearchService
from services.manual_price_service import (
    ManualPriceError,
    SUPPORTED_RETAILERS,
    fetch_product_details,
    get_saved_price,
    list_saved_prices,
    normalize_product_url,
    parse_price,
    retailer_for_url,
    save_product_price,
    save_product_without_price,
)
from services.product_offer_service import find_product_offers
from services.price_history_service import analyze_price_history
from services.ai_comparison_service import compare_products
from services.market_probability_service import build_market_probability_outlook
from services.live_listing_persistence import persist_live_listing_observations
from services.live_search_orchestrator import fetch_live_products
from services.smart_shopping_recommendation import build_recommendation
from services.retailer_links import normalize_retailer_url, unique_retailer_urls
from services.local_quick_buy_service import (
    find_local_shop_listings,
    get_owned_shop,
    get_public_shop,
    get_shop_dashboard,
    register_shop,
    search_product_catalog,
    update_shop_details,
    upsert_shop_inventory,
)

load_dotenv()


_INSECURE_SECRET_KEY = "dev-secret-key-change-me"


def _load_secret_key(value=None):
    """Require a configured signing key and reject the former public default."""
    secret_key = os.getenv("SECRET_KEY") if value is None else value
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise RuntimeError(
            "SECRET_KEY is required. Set a private value in your local .env file "
            "or configure SECRET_KEY in the production environment before starting PriceMind AI."
        )
    secret_key = secret_key.strip()
    if secret_key == _INSECURE_SECRET_KEY:
        raise RuntimeError(
            "SECRET_KEY is set to the insecure development value. Replace it with a private "
            "value in .env or the production environment before starting PriceMind AI."
        )
    return secret_key


app = Flask(__name__)
app.secret_key = _load_secret_key()

LIVE_SEARCH_CACHE_TTL = 60
LIVE_PRODUCT_TOKEN_MAX_AGE = 1800
logger = logging.getLogger(__name__)
_live_search_cache = {}
_live_search_cache_lock = Lock()
_live_product_serializer = URLSafeTimedSerializer(
    app.secret_key, salt="pricemind-live-product-details-v1"
)


def get_live_products(search_query, force_datablue=False):
    """Search Google first and use DataBlue only if Google has no usable results."""
    return fetch_live_products(
        search_query,
        force_datablue=force_datablue,
        google_service_factory=GoogleSearchService,
        datablue_service_factory=DataBlueService,
        cache=_live_search_cache,
        cache_lock=_live_search_cache_lock,
        cache_ttl=LIVE_SEARCH_CACHE_TTL,
    )


def _safe_search_return_path(value):
    """Accept only a local /search URL; never redirect to a supplied host."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or any(ord(char) < 32 for char in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or parsed.path != url_for("search_products"):
        return None
    return urlunsplit(("", "", parsed.path, parsed.query, ""))


def _search_return_path(search_query):
    if request.method == "GET" and request.args.get("query"):
        current = _safe_search_return_path(request.full_path)
        if current:
            return current
    return url_for("search_products", query=search_query) if search_query else url_for("home")


def _identity_tokens(name, brand=None):
    """Create an exact token identity; similarity alone never merges variants."""
    text = " ".join(part for part in (str(brand or ""), str(name or "")) if part)
    text = re.sub(r"(\d+)\s+(gb|tb|mah|mp|hz|inch|inches)\b", r"\1\2", text.casefold())
    return tuple(sorted(set(re.findall(r"[a-z0-9]+", text))))


def _valid_money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or amount <= 0 or amount > Decimal("99999999.99"):
        return None
    return amount.quantize(Decimal("0.01"))


def _discount_percentage(price, original_price):
    price = _valid_money(price)
    original_price = _valid_money(original_price)
    if price is None or original_price is None or original_price <= price:
        return None
    return ((original_price - price) * Decimal("100") / original_price).quantize(Decimal("0.1"))


def _validated_retailer_purchase_url(value, store_name):
    """Return a canonical purchase link only when its host matches the retailer."""
    normalized = normalize_retailer_url(value)
    if not normalized or not store_name:
        return None
    host = (urlsplit(normalized).hostname or "").casefold().removeprefix("www.")
    retailer_key = str(store_name).strip().casefold()
    for domain, retailer in SUPPORTED_RETAILERS.items():
        if (host == domain or host.endswith("." + domain)) and retailer.casefold() == retailer_key:
            return normalized
    return None


def _prepare_price_comparison(offers):
    """Normalize saved/live retailer prices and calculate only supported values."""
    usable_prices = []
    for offer in offers:
        offer["price"] = _valid_money(offer.get("price"))
        offer["original_price"] = _valid_money(offer.get("original_price"))
        offer["discount_percentage"] = _discount_percentage(
            offer["price"], offer["original_price"]
        )
        offer["purchase_url"] = _validated_retailer_purchase_url(
            offer.get("product_url"), offer.get("store_name")
        )
        if offer["price"] is not None:
            usable_prices.append(offer)
    lowest_offer = min(usable_prices, key=lambda offer: offer["price"]) if usable_prices else None
    for offer in offers:
        offer["is_lowest"] = offer is lowest_offer
    return lowest_offer


def _validated_live_product(item):
    """Validate provider output before signing it into a temporary details URL."""
    if not isinstance(item, dict):
        return None
    name = str(item.get("product_name") or "").strip()
    if not name or len(name) > 255:
        return None

    raw_url = item.get("official_product_url") or item.get("product_url")
    try:
        product_url = normalize_product_url(raw_url)
        retailer = retailer_for_url(product_url)
    except (ManualPriceError, TypeError, ValueError):
        return None

    supported_domains = tuple(SUPPORTED_RETAILERS)
    host = urlsplit(product_url).hostname or ""
    normalized_host = host.removeprefix("www.").casefold()
    matching_domain = next(
        (domain for domain in supported_domains
         if normalized_host == domain or normalized_host.endswith("." + domain)),
        None,
    )
    if matching_domain is None:
        return None

    supplied_store = str(item.get("store_name") or "").strip().casefold().removeprefix("www.")
    expected_store = SUPPORTED_RETAILERS[matching_domain].casefold()
    if supplied_store not in {expected_store, matching_domain, normalized_host}:
        return None

    currency = str(item.get("currency") or "INR").strip().upper()
    price = _valid_money(item.get("price")) if currency == "INR" else None
    original_price = _valid_money(item.get("original_price")) if currency == "INR" else None
    # Google snippets are not reliable discount evidence. Permit a reduction
    # only when the provider supplied structured price data, or DataBlue gave
    # an explicit original_price field.
    discount_supported = (
        item.get("price_is_structured") is True
        or (item.get("source_provider") == "DataBlue" and original_price is not None)
    )
    if not discount_supported or _discount_percentage(price, original_price) is None:
        original_price = None

    image_url = None
    if item.get("image_url"):
        try:
            image_url = normalize_product_url(item["image_url"])
        except (ManualPriceError, TypeError, ValueError):
            image_url = None

    brand = str(item.get("brand") or "").strip()[:100] or None
    category = str(item.get("category") or "Product").strip()[:100] or "Product"
    source = str(item.get("search_provider") or item.get("source_provider") or "Search provider")[:100]
    return {
        "product_id": None,
        "product_name": name,
        "brand": brand,
        "category": category,
        "image_url": image_url,
        "store_name": retailer,
        "price": price,
        "original_price": original_price,
        "discount_percentage": _discount_percentage(price, original_price),
        "product_url": product_url,
        "price_source": source,
        "availability": str(item.get("availability")).strip()[:100] if item.get("availability") else None,
        "last_updated": str(item.get("last_updated")) if item.get("last_updated") is not None else None,
        "identity": _identity_tokens(name, brand),
    }


def _group_saved_products(rows):
    """Collapse retailer-joined rows into one product while retaining prices."""
    grouped = {}
    for row in rows or []:
        product_id = row.get("product_id")
        if product_id is None:
            continue
        product = grouped.setdefault(product_id, {
            key: row.get(key)
            for key in ("product_id", "product_name", "brand", "category", "image_url")
        })
        store_key = row.get("store_id", row.get("store_name"))
        entry = {
            "store_id": row.get("store_id"),
            "store_name": row.get("store_name"),
            "price": _valid_money(row.get("price")),
            "original_price": _valid_money(row.get("original_price")),
            "product_url": row.get("product_url"),
            "price_source": row.get("price_source"),
            "last_updated": row.get("last_updated"),
        }
        entry["discount_percentage"] = _discount_percentage(entry["price"], entry["original_price"])
        existing = next((offer for offer in product.setdefault("retailer_prices", [])
                         if offer.get("store_id", offer.get("store_name")) == store_key), None)
        if existing is None:
            product["retailer_prices"].append(entry)
        elif existing.get("price") is None or (entry.get("price") is not None and entry["price"] < existing["price"]):
            product["retailer_prices"].remove(existing)
            product["retailer_prices"].append(entry)

    products = list(grouped.values())
    for product in products:
        product["retailer_prices"].sort(
            key=lambda offer: (offer.get("price") is None, offer.get("price") or Decimal("0"))
        )
        lowest = product["retailer_prices"][0] if product["retailer_prices"] else {}
        product.update({
            "store_name": lowest.get("store_name"),
            "price": lowest.get("price"),
            "original_price": lowest.get("original_price"),
            "discount_percentage": lowest.get("discount_percentage"),
            "product_url": lowest.get("product_url"),
            "last_updated": lowest.get("last_updated"),
            "identity": _identity_tokens(product.get("product_name"), product.get("brand")),
        })
    return products


def _group_live_products(items, saved_products):
    """Group exact-token live identities without hiding unsaved retailer offers."""
    saved_urls_by_identity = {}
    for saved_product in saved_products or []:
        identity = saved_product.get("identity")
        if not identity:
            continue
        urls = saved_urls_by_identity.setdefault(identity, set())
        urls.update(
            offer.get("product_url")
            for offer in saved_product.get("retailer_prices", [])
            if offer.get("product_url")
        )

    groups = {}
    for item in items or []:
        product = _validated_live_product(item)
        if not product or not product["identity"]:
            continue
        if product["product_url"] in saved_urls_by_identity.get(product["identity"], set()):
            continue
        groups.setdefault(product["identity"], []).append(product)

    cards = []
    for identity, matches in groups.items():
        urls_per_retailer = {}
        for match in matches:
            urls_per_retailer.setdefault(match["store_name"], set()).add(match["product_url"])
        # Different URLs at one retailer may encode different variants; do not
        # collapse that ambiguous group into a single live product card.
        if any(len(urls) > 1 for urls in urls_per_retailer.values()):
            cards.extend(matches)
            continue

        first = dict(matches[0])
        retailer_prices = []
        seen = set()
        for match in matches:
            key = (match["store_name"], match["product_url"])
            if key in seen:
                continue
            seen.add(key)
            retailer_prices.append({
                key: match.get(key)
                for key in ("store_name", "price", "original_price", "discount_percentage",
                            "product_url", "price_source", "availability", "last_updated")
            })
        retailer_prices.sort(key=lambda offer: (offer["price"] is None, offer["price"] or Decimal("0")))
        lowest = retailer_prices[0]
        first.update(lowest)
        first["retailer_prices"] = retailer_prices
        cards.append(first)

    return cards


def _live_product_with_offers(product, retailer_prices):
    """Copy one live identity with only the retailer offers in its route group."""
    card = dict(product)
    offers = [dict(offer) for offer in retailer_prices]
    offers.sort(
        key=lambda offer: (
            _valid_money(offer.get("price")) is None,
            _valid_money(offer.get("price")) or Decimal("0"),
        )
    )
    card["retailer_prices"] = offers
    lowest = offers[0]
    for key in (
        "store_name",
        "price",
        "original_price",
        "discount_percentage",
        "product_url",
        "price_source",
        "availability",
        "last_updated",
    ):
        card[key] = lowest.get(key)
    return card


def _live_product_details_cards(product, persisted_listing_ids, back_url):
    """Split one live identity into per-product saved cards and a temporary remainder."""
    retailer_prices = product.get("retailer_prices")
    if not isinstance(retailer_prices, list) or not retailer_prices:
        retailer_prices = [{
            key: product.get(key)
            for key in (
                "store_name",
                "price",
                "original_price",
                "discount_percentage",
                "product_url",
                "price_source",
                "availability",
                "last_updated",
            )
        }]

    persisted_groups = {}
    temporary_offers = []
    for offer in retailer_prices:
        if not isinstance(offer, dict):
            continue
        product_id = persisted_listing_ids.get(offer.get("product_url"))
        if product_id is not None and _valid_money(offer.get("price")) is not None:
            persisted_groups.setdefault(product_id, []).append(offer)
        else:
            temporary_offers.append(offer)

    cards = []
    for product_id, offers in persisted_groups.items():
        card = _live_product_with_offers(product, offers)
        card["product_id"] = product_id
        card["details_url"] = url_for(
            "product_details", product_id=product_id, return_to=back_url
        )
        cards.append(card)

    if temporary_offers:
        card = _live_product_with_offers(product, temporary_offers)
        card["product_id"] = None
        card["details_url"] = url_for(
            "live_product_details",
            token=_live_product_token(card, back_url),
        )
        cards.append(card)

    return cards


def _live_product_token(product, back_url):
    payload = {
        "product": {key: product.get(key) for key in (
            "product_name", "brand", "category", "image_url", "price", "original_price",
            "discount_percentage", "store_name", "product_url", "price_source", "availability", "last_updated",
        )},
        "retailer_prices": [dict(offer) for offer in product.get("retailer_prices", [])],
        "back_url": back_url,
    }
    for offer in payload["retailer_prices"]:
        for key in ("price", "original_price", "discount_percentage"):
            if offer.get(key) is not None:
                offer[key] = str(offer[key])
    for key in ("price", "original_price", "discount_percentage"):
        if payload["product"].get(key) is not None:
            payload["product"][key] = str(payload["product"][key])
    return _live_product_serializer.dumps(payload)


# =========================================================
# LOGIN REQUIRED DECORATOR
# =========================================================
def login_required(view):
    """Redirect unauthenticated users to the login page."""

    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to access that page.", "warning")
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped_view


def _local_shop_csrf_token():
    token = session.get("_local_shop_csrf_token")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        session["_local_shop_csrf_token"] = token
    return token


def _validate_local_shop_csrf_token():
    expected = session.get("_local_shop_csrf_token")
    submitted = request.form.get("local_shop_csrf_token")
    if (
        not isinstance(expected, str)
        or not isinstance(submitted, str)
        or not hmac.compare_digest(expected, submitted)
    ):
        abort(400)


@app.context_processor
def inject_local_shop_csrf_token():
    return {"local_shop_csrf_token": _local_shop_csrf_token}


# =========================================================
# HOME PAGE
# =========================================================
@app.route("/")
def home():
    return render_template("home.html")


def _safe_external_url(value):
    """Allow only absolute HTTP(S) retailer URLs."""
    return normalize_retailer_url(value)


def _reliable_discount_percentage(price, original_price):
    """Calculate a discount only from two valid prices with a real reduction."""
    try:
        current = Decimal(str(price))
        original = Decimal(str(original_price))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not current.is_finite() or not original.is_finite() or current < 0 or original <= current:
        return None
    percentage = ((original - current) * Decimal("100") / original).quantize(Decimal("0.1"))
    return int(percentage) if percentage == percentage.to_integral_value() else percentage


@app.route("/today-best-deals", methods=["GET"])
def today_best_deals():
    """Show saved, validated retailer offers without contacting the ingestion source."""
    offers = []
    message = None
    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """SELECT offer.product_name, offer.price, offer.original_price, offer.retailer_name,
                      offer.product_url, offer.additional_retailer_urls, offer.offer_type
               FROM telegram_offers AS offer
               ORDER BY offer.created_at DESC, offer.telegram_offer_id DESC"""
        )
        for offer in cursor.fetchall():
            offer["product_url"] = _safe_external_url(offer.get("product_url"))
            offer["discount_percentage"] = _reliable_discount_percentage(
                offer.get("price"), offer.get("original_price")
            )
            offer["description"] = "Product details are not available." if offer.get("product_name") else None
            offer["offer_details"] = (
                "Offer details are not available."
                if offer.get("offer_type") == "general_discount"
                else None
            )
            try:
                additional = offer.get("additional_retailer_urls") or []
                if isinstance(additional, str):
                    additional = json.loads(additional)
                if not isinstance(additional, list):
                    additional = []
            except (TypeError, ValueError, json.JSONDecodeError):
                additional = []
            offer["additional_retailer_urls"] = unique_retailer_urls(
                additional, exclude=[offer["product_url"]]
            )
            offers.append(offer)
    except Exception:
        logger.exception("Could not load saved deals")
        message = "Today's deals are temporarily unavailable. Please try again later."
    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None:
            connection.close()
    return render_template("today_best_deals.html", offers=offers, message=message)


@app.route("/telegram-offers", methods=["GET"])
def telegram_offers_legacy_redirect():
    """Keep the former public offers URL pointing at the current deals page."""
    return redirect(url_for("today_best_deals"), code=302)


# =========================================================
# DATABASE CONNECTION TEST
# =========================================================
@app.route("/test-db")
def test_db():
    connection = get_db_connection()
    connection.close()

    return "PriceMind AI database connection successful!"


# =========================================================
# PRODUCT SEARCH - MYSQL + LIVE RETAILER RESULTS
# =========================================================
def _filter_relevant_live_products(
    live_products, query_terms, phone_search, phone_accessory_terms
):
    """Filter live provider results by name, brand, and category terms."""
    relevant = []
    for product in live_products:
        searchable = " ".join(
            str(product.get(field) or "")
            for field in ("product_name", "brand", "category")
        )
        searchable_terms = re.findall(r"[a-z0-9]+", searchable.lower())
        if phone_search and phone_accessory_terms.intersection(searchable_terms):
            continue
        if all(term in searchable_terms for term in query_terms):
            product["product_id"] = None
            product["category"] = product.get("category", "Product")
            relevant.append(product)
    return relevant


def _like_search_pattern(value):
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@app.route("/search", methods=["GET", "POST"])
def search_products():
    search_query = request.values.get("query", "").strip()

    if not search_query:
        return render_template(
            "search_results.html",
            products=[],
            search_query="",
            message="Please enter a product name.",
            provider=None,
            back_url=url_for("home"),
        )
    if len(search_query) > 200:
        return render_template("search_results.html", products=[], search_query="",
                               message="Please keep your search under 200 characters.", provider=None,
                               back_url=url_for("home"))
    back_url = _search_return_path(search_query)

    # -----------------------------------------------------
    # 1. Search live Amazon, Flipkart, and AJIO products.
    # -----------------------------------------------------
    live_products = get_live_products(search_query)
    provider = live_products[0].get("search_provider") if live_products else None

    # -----------------------------------------------------
    # 2. Filter irrelevant live product results
    # -----------------------------------------------------
    query_terms = re.findall(
        r"[a-z0-9]+",
        search_query.lower(),
    )

    ignored_terms = {
        "the",
        "and",
        "for",
        "with",
        "buy",
        "best",
        "price",
        "online",
    }

    query_terms = [
        term
        for term in query_terms
        if term not in ignored_terms
    ]

    relevant_products = []
    phone_search = any(
        term in {"phone", "mobile", "smartphone", "iphone", "samsung"}
        for term in query_terms
    )
    phone_accessory_terms = {
        "case", "cover", "charger", "cable", "adapter", "earphone",
        "earphones", "headphone", "headphones", "screen", "protector",
        "tempered", "glass", "skin", "sleeve", "holder", "stand",
        "mount", "battery", "powerbank",
    }

    relevant_products = _filter_relevant_live_products(
        live_products, query_terms, phone_search, phone_accessory_terms
    )

    # A syntactically valid Google result can still be irrelevant to the user's
    # query. In that case treat Google as having no usable results and retry
    # against DataBlue before rendering the page.
    if provider == "Google Search" and not relevant_products:
        live_products = get_live_products(search_query, force_datablue=True)
        provider = live_products[0].get("search_provider") if live_products else None
        relevant_products = _filter_relevant_live_products(
            live_products, query_terms, phone_search, phone_accessory_terms
        )

    try:
        persisted_listing_ids = persist_live_listing_observations(
            relevant_products, search_query
        )
    except Exception:
        logger.exception(
            "Live search results could not be persisted; keeping them temporary"
        )
        persisted_listing_ids = {}

    # -----------------------------------------------------
    # Load saved products after live prices have been persisted so the first
    # search displays their current saved values instead of a stale snapshot.
    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        like_pattern = _like_search_pattern(search_query)
        cursor.execute(
            """SELECT p.product_id, s.store_id, p.product_name, p.brand, p.category,
                      p.image_url, s.store_name, pp.price, pp.product_url, pp.original_price,
                      pp.price_source, pp.last_updated
               FROM products p
               LEFT JOIN product_prices pp ON p.product_id = pp.product_id
               LEFT JOIN stores s ON pp.store_id = s.store_id
               WHERE (p.product_name LIKE %s
                      OR COALESCE(p.brand, '') LIKE %s
                      OR COALESCE(p.category, '') LIKE %s)
               ORDER BY pp.price ASC""",
            (like_pattern, like_pattern, like_pattern),
        )
        database_products = cursor.fetchall()
    except Exception:
        logger.exception("Database product lookup failed")
        database_products = []
    finally:
        if "cursor" in locals() and cursor is not None:
            cursor.close()
        if "connection" in locals() and connection is not None:
            connection.close()

    # -----------------------------------------------------
    # 3. Group saved retailer rows and remove exact live duplicates.
    # -----------------------------------------------------
    database_products = _group_saved_products(database_products)
    live_products = _group_live_products(relevant_products, database_products)
    for product in database_products:
        product["details_url"] = url_for(
            "product_details", product_id=product["product_id"], return_to=back_url
        )
    live_products = [
        card
        for product in live_products
        for card in _live_product_details_cards(
            product,
            persisted_listing_ids if isinstance(persisted_listing_ids, Mapping) else {},
            back_url,
        )
    ]
    products = database_products + live_products

    # -----------------------------------------------------
    # 5. Sort all results by price
    # -----------------------------------------------------
    products.sort(
        key=lambda item: (
            item.get("price") is None,
            float(item.get("price") or 0),
        )
    )

    # -----------------------------------------------------
    # 6. Prepare search result message
    # -----------------------------------------------------
    if products:
        message = (
            f"Found {len(products)} matching result(s) "
            "from your database and product search."
        )
    else:
        message = "Product search is temporarily unavailable. Please try again later."

    return render_template(
        "search_results.html",
        products=products,
        search_query=search_query,
        message=message,
        provider=provider,
        back_url=back_url,
    )


# =========================================================
# AI PRODUCT COMPARISON
# =========================================================
@app.route("/compare", methods=["GET"])
def compare():
    """Render the AI Product Comparison dashboard."""
    return render_template("compare.html")


@app.route("/api/compare/search", methods=["GET"])
def api_compare_search():
    """Search products for comparison using existing product search."""
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"products": []})

    # Use the existing live product search
    try:
        live_products = get_live_products(query)
    except Exception as e:
        logger.exception("Compare search failed")
        return jsonify({"products": [], "error": str(e)}), 500

    # Normalize to comparison-friendly format
    results = []
    for p in (live_products or [])[:20]:
        results.append({
            "product_id": p.get("product_id"),
            "product_name": p.get("product_name", "Unknown Product"),
            "brand": p.get("brand"),
            "category": p.get("category", "Product"),
            "store_name": p.get("store_name", "Retailer"),
            "current_price": p.get("price"),
            "original_price": p.get("original_price"),
            "product_url": p.get("product_url"),
            "availability": p.get("availability"),
            "last_updated": p.get("last_updated"),
            "specifications": p.get("specifications", {}),
            "image_url": p.get("image_url"),
        })
    return jsonify({"products": results})


@app.route("/api/compare/analyze", methods=["POST"])
def api_compare_analyze():
    """Analyze selected products and return AI comparison results."""
    data = request.get_json(silent=True) or {}
    products = data.get("products", [])
    user_priority = data.get("user_priority", "best_overall_value")

    if not isinstance(products, list) or len(products) < 2:
        return jsonify({
            "error": "At least 2 products are required for comparison.",
            "insufficient_data": True
        }), 400

    if len(products) > 4:
        return jsonify({
            "error": "A maximum of 4 products can be compared at once.",
            "insufficient_data": True
        }), 400

    # Normalize product data for comparison service
    normalized = []
    for p in products:
        normalized.append({
            "product_name": p.get("product_name", "Unknown Product"),
            "store_name": p.get("store_name", "Retailer"),
            "current_price": p.get("current_price"),
            "original_price": p.get("original_price"),
            "product_url": p.get("product_url"),
            "availability": p.get("availability", "Not recorded"),
            "last_updated": p.get("last_updated"),
            "specifications": p.get("specifications", {}),
            "category": p.get("category", "Product"),
            "forecasts": p.get("forecasts", {}),
            "image_url": p.get("image_url"),
        })

    try:
        result = compare_products(normalized, user_priorities=[user_priority])
        return jsonify(result)
    except Exception as e:
        logger.exception("Compare analysis failed")
        return jsonify({
            "error": "Analysis failed. Please try again.",
            "insufficient_data": True
        }), 500


@app.route("/products/<int:product_id>", methods=["GET", "POST"])
def product_details(product_id):
    """Show a stored product and analyze each retailer's history separately."""
    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT product_id, product_name, brand, category, image_url
            FROM products
            WHERE product_id = %s
            LIMIT 1
            """,
            (product_id,),
        )
        product = cursor.fetchone()
        if product is None:
            offers = []
        else:
            cursor.execute(
                """
                SELECT pp.product_id, pp.store_id, s.store_name, pp.price, pp.last_updated,
                       pp.original_price, pp.product_url, pp.price_source
                FROM product_prices AS pp
                INNER JOIN stores AS s ON s.store_id = pp.store_id
                WHERE pp.product_id = %s
                ORDER BY s.store_name ASC
                """,
                (product_id,),
            )
            offers = cursor.fetchall()
    except Exception:
        logger.exception("Could not load product details for product_id=%s", product_id)
        abort(503)
    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None:
            connection.close()

    if product is None:
        abort(404)

    for offer in offers:
        offer["product_id"] = product_id

    # Keep each retailer's history independent. Never call the service without
    # store_id here, since that would mix separate retailer price series.
    raw_forecast_panels = load_dashboard_forecasts(
        product_id, [offer["store_id"] for offer in offers]
    )
    forecast_panels, has_available_forecast = _prepare_forecast_panels(
        raw_forecast_panels, [offer["store_id"] for offer in offers]
    )
    for offer in offers:
        offer["history"] = analyze_price_history(product_id, offer["store_id"])
        offer["forecasts"] = forecast_panels.get(offer["store_id"], {})
        offer["chart_data"] = _prepare_price_chart_data(
            offer["history"], offer["forecasts"], offer.get("store_name")
        )
    market_probability_outlook = build_market_probability_outlook(
        product_id,
        offers,
        {offer["store_id"]: offer["history"] for offer in offers},
    )
    for offer in offers:
        offer["recommendation"] = build_recommendation(
            offer.get("price"),
            offer.get("last_updated"),
            offer["history"],
            offer["forecasts"],
            market_outlook=market_probability_outlook,
        )
    lowest_offer = _prepare_price_comparison(offers)
    verified_online_offer = min(
        (
            offer for offer in offers
            if offer.get("price") is not None and offer.get("purchase_url")
        ),
        key=lambda offer: offer["price"],
        default=None,
    )
    local_location = request.values.get("local_location", "").strip()
    local_latitude = request.values.get("customer_lat", "").strip()
    local_longitude = request.values.get("customer_lon", "").strip()
    local_sort = request.values.get(
        "local_sort",
        "distance" if local_latitude and local_longitude else "price",
    )
    local_listings = []
    local_search_error = None
    try:
        local_listings = find_local_shop_listings(
            product_id,
            location=local_location,
            customer_lat=local_latitude,
            customer_lon=local_longitude,
            sort_by=local_sort,
            online_lowest_price=(
                verified_online_offer["price"] if verified_online_offer else None
            ),
        )
    except ValueError as error:
        local_search_error = str(error)
    except Exception:
        logger.exception("Could not load local listings for product_id=%s", product_id)
        local_search_error = "Local shop listings are temporarily unavailable."

    return render_template(
        "product_details.html",
        product=product,
        offers=offers,
        lowest_offer=lowest_offer,
        back_url=_safe_search_return_path(request.args.get("return_to")) or url_for("home"),
        is_live=False,
        market_probability_outlook=market_probability_outlook,
        has_available_forecast=has_available_forecast,
        local_listings=local_listings,
        local_location=local_location,
        local_latitude=local_latitude,
        local_longitude=local_longitude,
        local_sort=local_sort,
        local_search_error=local_search_error,
    )


@app.route("/local-quick-buy", methods=["GET", "POST"])
def local_quick_buy():
    query = request.values.get("product_query", "").strip()
    location = request.values.get("local_location", "").strip()
    customer_lat = request.values.get("customer_lat", "").strip()
    customer_lon = request.values.get("customer_lon", "").strip()
    sort_by = request.values.get(
        "local_sort", "distance" if customer_lat and customer_lon else "price"
    )
    products = []
    search_error = None
    if query:
        try:
            products = search_product_catalog(query)
        except ValueError as error:
            search_error = str(error)
        except Exception:
            logger.exception("Local Quick Buy catalog search failed")
            search_error = "Product search is temporarily unavailable."
    return render_template(
        "local_quick_buy.html",
        query=query,
        location=location,
        customer_lat=customer_lat,
        customer_lon=customer_lon,
        sort_by=sort_by,
        products=products,
        search_error=search_error,
    )


@app.route("/local-shops/<int:shop_id>")
def local_shop_details(shop_id):
    try:
        shop = get_public_shop(shop_id)
    except Exception:
        logger.exception("Could not load public local shop details for shop_id=%s", shop_id)
        abort(503)
    if shop is None:
        abort(404)
    return render_template("local_shop_details.html", shop=shop)


@app.route("/shop/register", methods=["GET", "POST"])
@login_required
def shop_register():
    if request.method == "GET":
        try:
            shop = get_owned_shop(session["user_id"])
        except Exception:
            logger.exception("Could not check shop ownership for user_id=%s", session["user_id"])
            abort(503)
        if shop is not None:
            return redirect(url_for("shop_dashboard"))
        return render_template("shop_register.html")

    _validate_local_shop_csrf_token()
    try:
        register_shop(session["user_id"], request.form)
    except ValueError as error:
        return render_template("shop_register.html", form_error=str(error)), 400
    except Exception:
        logger.exception("Could not register local shop for user_id=%s", session["user_id"])
        abort(503)
    flash("Your shop is registered. Add products and current stock details.", "success")
    return redirect(url_for("shop_dashboard"))


@app.route("/shop/dashboard")
@login_required
def shop_dashboard():
    try:
        dashboard_data = get_shop_dashboard(session["user_id"])
    except PermissionError:
        abort(403)
    except Exception:
        logger.exception("Could not load shop dashboard for user_id=%s", session["user_id"])
        abort(503)
    return render_template("shop_dashboard.html", **dashboard_data)


@app.route("/shop/settings", methods=["POST"])
@login_required
def shop_settings():
    _validate_local_shop_csrf_token()
    try:
        update_shop_details(
            session["user_id"], request.form.get("shop_id"), request.form
        )
    except PermissionError:
        abort(403)
    except ValueError as error:
        flash(str(error), "danger")
    except Exception:
        logger.exception("Could not update shop for user_id=%s", session["user_id"])
        abort(503)
    else:
        flash("Shop details updated.", "success")
    return redirect(url_for("shop_dashboard"))


@app.route("/shop/inventory", methods=["POST"])
@login_required
def shop_inventory():
    _validate_local_shop_csrf_token()
    try:
        upsert_shop_inventory(
            session["user_id"],
            request.form.get("shop_id"),
            request.form.get("product_id"),
            request.form,
        )
    except PermissionError:
        abort(403)
    except LookupError as error:
        flash(str(error), "danger")
    except ValueError as error:
        flash(str(error), "danger")
    except Exception:
        logger.exception("Could not update shop inventory for user_id=%s", session["user_id"])
        abort(503)
    else:
        flash("Product and stock details saved.", "success")
    return redirect(url_for("shop_dashboard"))


def _unavailable_forecast(reason):
    return {"available": False, "reason": reason}


def _normalize_forecast_status(status):
    """Return a template-safe status, treating incomplete estimates as unavailable."""
    if not isinstance(status, Mapping):
        return _unavailable_forecast("No eligible forecast has been generated.")
    if status.get("available") is not True:
        reason = status.get("reason")
        return _unavailable_forecast(
            reason.strip() if isinstance(reason, str) and reason.strip()
            else "No eligible forecast has been generated."
        )

    estimate = status.get("forecast")
    if not isinstance(estimate, Mapping):
        return _unavailable_forecast("Forecast data is incomplete or invalid.")

    normalized_estimate = dict(estimate)
    for field in ("predicted_price", "lower_bound", "upper_bound", "prediction_interval_level"):
        value = estimate.get(field)
        if value is None and field != "predicted_price":
            normalized_estimate[field] = None
            continue
        if isinstance(value, bool):
            return _unavailable_forecast("Forecast data is incomplete or invalid.")
        try:
            value = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            return _unavailable_forecast("Forecast data is incomplete or invalid.")
        if not value.is_finite():
            return _unavailable_forecast("Forecast data is incomplete or invalid.")
        normalized_estimate[field] = value

    prediction_date = estimate.get("prediction_date")
    observation_count = estimate.get("training_observation_count")
    if (
        not isinstance(prediction_date, (date, datetime))
        or isinstance(observation_count, bool)
        or not isinstance(observation_count, int)
        or observation_count < 0
        or not isinstance(estimate.get("model_name"), str)
        or not estimate["model_name"].strip()
        or estimate.get("created_at") is None
        or normalized_estimate["predicted_price"] <= 0
        or (
            normalized_estimate["lower_bound"] is not None
            and normalized_estimate["lower_bound"] <= 0
        )
        or (
            normalized_estimate["upper_bound"] is not None
            and normalized_estimate["upper_bound"] <= 0
        )
        or (
            normalized_estimate["lower_bound"] is not None
            and normalized_estimate["upper_bound"] is not None
            and normalized_estimate["lower_bound"] > normalized_estimate["upper_bound"]
        )
        or (
            normalized_estimate["prediction_interval_level"] is not None
            and not Decimal("0")
            < normalized_estimate["prediction_interval_level"]
            < Decimal("100")
        )
    ):
        return _unavailable_forecast("Forecast data is incomplete or invalid.")

    return {
        "available": True,
        "reason": None,
        "forecast": normalized_estimate,
    }


def _prepare_forecast_panels(forecast_panels, store_ids):
    """Normalize panel data and determine whether any retailer has a valid estimate."""
    if not isinstance(forecast_panels, Mapping):
        forecast_panels = {}

    normalized_panels = {}
    has_available_forecast = False
    for store_id in store_ids:
        store_forecasts = forecast_panels.get(store_id)
        if not isinstance(store_forecasts, Mapping):
            store_forecasts = {}
        normalized_store_forecasts = {
            horizon: _normalize_forecast_status(store_forecasts.get(horizon))
            for horizon in (7, 30)
        }
        normalized_panels[store_id] = normalized_store_forecasts
        has_available_forecast = has_available_forecast or any(
            status["available"] for status in normalized_store_forecasts.values()
        )

    return normalized_panels, has_available_forecast


def _prepare_price_chart_data(history, forecasts, store_name):
    """Prepare actual observations and saved forecasts for date-aligned charts."""
    history = history if isinstance(history, Mapping) else {}
    observations = []
    discount_observations = []
    for observation in history.get("observations", []):
        if not isinstance(observation, Mapping):
            continue
        timestamp = _chart_timestamp(observation.get("recorded_at"))
        price = _chart_price(observation.get("price"))
        if timestamp is not None and price is not None:
            serialized, order = timestamp
            observations.append((order, {"date": serialized, "price": price}))
            discount_pct = observation.get("discount_percentage")
            if discount_pct is not None and not isinstance(discount_pct, bool):
                try:
                    discount_val = Decimal(str(discount_pct))
                except (InvalidOperation, TypeError, ValueError, OverflowError):
                    discount_val = None
                if discount_val is not None and discount_val.is_finite() and discount_val > 0:
                    discount_observations.append((
                        order,
                        {
                            "date": serialized,
                            "discount_percentage": format(discount_val.quantize(Decimal("0.01")), "f"),
                        },
                    ))
    observations.sort(key=lambda item: item[0])
    discount_observations.sort(key=lambda item: item[0])

    forecasts = forecasts if isinstance(forecasts, Mapping) else {}
    chart_forecasts = {}
    for horizon in (7, 30):
        status = forecasts.get(horizon)
        if not isinstance(status, Mapping) or status.get("available") is not True:
            reason = status.get("reason") if isinstance(status, Mapping) else None
            chart_forecasts[horizon] = {
                "available": False,
                "reason": reason or "No eligible forecast has been generated.",
            }
            continue

        estimate = status.get("forecast")
        if not isinstance(estimate, Mapping):
            chart_forecasts[horizon] = {
                "available": False,
                "reason": "Saved forecast data is incomplete.",
            }
            continue
        target_date = _chart_target_date(estimate.get("prediction_date"))
        price = _chart_price(estimate.get("predicted_price"))
        if target_date is None or price is None:
            chart_forecasts[horizon] = {
                "available": False,
                "reason": "Saved forecast data is incomplete.",
            }
            continue

        chart_forecast = {
            "available": True,
            "date": target_date,
            "price": price,
            "lower_bound": _chart_price(estimate.get("lower_bound")),
            "upper_bound": _chart_price(estimate.get("upper_bound")),
            "prediction_interval_level": _chart_price(
                estimate.get("prediction_interval_level")
            ),
        }
        lower_bound = chart_forecast["lower_bound"]
        upper_bound = chart_forecast["upper_bound"]
        if lower_bound is None or upper_bound is None:
            chart_forecast["lower_bound"] = None
            chart_forecast["upper_bound"] = None
            chart_forecast["prediction_interval_level"] = None
        chart_forecasts[horizon] = chart_forecast

    return {
        "store_name": store_name or "Retailer",
        "history_error": bool(history.get("error")),
        "observations": [item[1] for item in observations],
        "discount_observations": [item[1] for item in discount_observations],
        "forecasts": chart_forecasts,
    }


def _chart_timestamp(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None

    if parsed.utcoffset() is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.isoformat(), parsed


def _chart_target_date(value):
    if isinstance(value, datetime):
        if value.utcoffset() is not None:
            value = value.astimezone(timezone.utc)
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10]).isoformat()
        except ValueError:
            return None
    return None


def _chart_price(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return format(amount, "f")


@app.route("/products/live/<token>")
def live_product_details(token):
    """Render a short-lived signed search result without saving it as a product."""
    try:
        payload = _live_product_serializer.loads(token, max_age=LIVE_PRODUCT_TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired):
        abort(404)

    product = payload.get("product") if isinstance(payload, dict) else None
    if not isinstance(product, dict) or not product.get("product_name") or not product.get("product_url"):
        abort(404)

    back_url = _safe_search_return_path(payload.get("back_url")) or url_for("home")
    retailer_prices = payload.get("retailer_prices")
    if not isinstance(retailer_prices, list) or not retailer_prices:
        retailer_prices = [{
            "store_name": product.get("store_name"),
            "price": product.get("price"),
            "original_price": product.get("original_price"),
            "discount_percentage": product.get("discount_percentage"),
            "product_url": product.get("product_url"),
            "price_source": product.get("price_source"),
            "last_updated": product.get("last_updated"),
        }]

    empty_history = {
        "observation_count": 0,
        "observations": [],
        "highest_price": None,
        "lowest_price": None,
        "average_price": None,
        "previous_price": None,
        "current_price": None,
        "price_change_percentage": None,
        "trend": "Insufficient data",
    }
    offers = []
    for retailer_price in retailer_prices:
        if not isinstance(retailer_price, dict):
            continue
        offer = dict(retailer_price)
        offer["price"] = _valid_money(offer.get("price"))
        offer["original_price"] = _valid_money(offer.get("original_price"))
        offer["discount_percentage"] = _valid_money(offer.get("discount_percentage"))
        offer["history"] = empty_history
        offer["recommendation"] = build_recommendation(
            offer.get("price"),
            offer.get("last_updated"),
            offer["history"],
            {},
        )
        offers.append(offer)
    lowest_offer = _prepare_price_comparison(offers)

    return render_template(
        "product_details.html",
        product=product,
        offers=offers,
        lowest_offer=lowest_offer,
        back_url=back_url,
        is_live=True,
        live_token=token,
    )


@app.route("/products/live/<token>/save", methods=["POST"])
def save_live_product(token):
    """Persist a temporary live listing so historical price tracking can begin."""
    try:
        payload = _live_product_serializer.loads(token, max_age=LIVE_PRODUCT_TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired):
        abort(404)

    product = payload.get("product") if isinstance(payload, dict) else None
    if not isinstance(product, dict) or not product.get("product_name") or not product.get("product_url"):
        abort(404)

    retailer_prices = payload.get("retailer_prices")
    listings = retailer_prices if isinstance(retailer_prices, list) and retailer_prices else [product]
    persisted = persist_live_listing_observations(listings, product["product_name"])
    if persisted:
        product_id = next(iter(persisted.values()))
        flash("Product saved! Historical price tracking has started.", "success")
        return redirect(url_for("product_details", product_id=product_id))

    flash("Could not save this temporary listing for tracking.", "warning")
    return redirect(url_for("live_product_details", token=token))


def _render_manual_products(pending=None, message=None):
    try:
        products = list_saved_prices()
    except Exception:
        # The migration may not have been run yet, or the database may be down.
        products = []
        if not message:
            message = (
                "Saved prices are unavailable. Check the database connection "
                "and run migrate_manual_prices.py if you have not already."
            )

    return render_template(
        "manual_products.html",
        products=products,
        pending=pending,
        message=message,
    )


def _provider_result_for_exact_url(product_url):
    """Return provider metadata only when a search result matches this URL."""
    try:
        expected_url = normalize_product_url(product_url)
        for product in get_live_products(product_url):
            candidate_url = product.get("product_url")
            if candidate_url and normalize_product_url(candidate_url) == expected_url:
                return product
    except Exception:
        logger.info("Could not resolve metadata for the supplied product URL.")
    return None


@app.route("/manual-products", methods=["GET", "POST"])
def manual_products():
    """Add a product URL, save a manual price, or refresh a saved offer."""

    if request.method == "GET":
        return _render_manual_products()

    action = request.form.get("action", "add")

    if action in {"add", "refresh"}:
        saved_offer = None
        pending = None
        image_url = None
        try:
            if action == "refresh":
                price_id = int(request.form.get("price_id", ""))
                saved_offer = get_saved_price(price_id)
                if not saved_offer:
                    raise ManualPriceError("That saved product could not be found.")
                product_name = saved_offer["product_name"]
                product_url = normalize_product_url(saved_offer["product_url"])
            else:
                price_id = None
                product_name = request.form.get("product_name", "").strip()
                raw_product_url = request.form.get("product_url", "").strip()
                raw_image_url = request.form.get("image_url", "").strip()
                product_url = normalize_product_url(raw_product_url) if raw_product_url else None
                image_url = normalize_product_url(raw_image_url) if raw_image_url else None
                if not product_url:
                    if not product_name:
                        raise ManualPriceError("Enter a product name or choose a search result.")
                    saved = save_product_without_price(
                        product_name=product_name,
                        image_url=image_url,
                        brand=request.form.get("brand", "").strip() or None,
                    )
                    flash(
                        "Product added to your product list. Add a retailer URL and price later to compare offers.",
                        "success",
                    )
                    return redirect(url_for("manual_products"))

                if not product_name:
                    # Use structured metadata only from hosts explicitly enabled
                    # by the existing safe product metadata service.
                    try:
                        details = fetch_product_details(product_url)
                    except ManualPriceError:
                        matched = _provider_result_for_exact_url(product_url)
                        if not matched:
                            raise
                        product_name = matched.get("product_name", "")
                        image_url = image_url or matched.get("image_url")
                        raise ManualPriceError(
                            "Product name and image were found. Enter the current price to save this retailer offer."
                        )
                    product_name = details["product_name"]
                else:
                    details = fetch_product_details(product_url, product_name)

            if action == "refresh":
                details = fetch_product_details(product_url, product_name)
            saved = save_product_price(
                product_name=product_name or details["product_name"],
                brand=details.get("brand") or (saved_offer or {}).get("brand"),
                price=details["price"],
                original_price=details.get("original_price"),
                product_url=product_url,
                image_url=details.get("image_url") or image_url or (saved_offer or {}).get("image_url"),
                store_name=details["store_name"],
                price_source="automatic",
            )
            flash(
                "Price refreshed from structured product data."
                if action == "refresh"
                else "Product price was extracted and saved."
                if not saved["duplicate_url"]
                else "This product URL was already saved; its price was updated.",
                "success",
            )
            return redirect(url_for("manual_products"))

        except ManualPriceError as error:
            if saved_offer:
                pending = {
                    "action": "manual_refresh",
                    "price_id": saved_offer["price_id"],
                    "product_name": saved_offer["product_name"],
                    "product_url": saved_offer["product_url"],
                    "store_name": saved_offer["store_name"],
                    "price": saved_offer["price"],
                    "original_price": saved_offer["original_price"],
                }
            elif action == "add" and request.form.get("product_url"):
                try:
                    product_url = normalize_product_url(
                        request.form.get("product_url", "")
                    )
                    pending = {
                        "action": "manual_add",
                        "product_name": locals().get("product_name") or request.form.get("product_name", "").strip(),
                        "product_url": product_url,
                        "store_name": retailer_for_url(product_url),
                        "image_url": locals().get("image_url") or request.form.get("image_url", "").strip(),
                    }
                except ManualPriceError:
                    pending = None
            return _render_manual_products(pending, str(error))
        except Exception:
            print("Manual product price could not be saved or refreshed.")
            return _render_manual_products(
                pending,
                "The product could not be saved. Check the database migration and try again.",
            )

    if action in {"manual_add", "manual_refresh"}:
        try:
            price = parse_price(request.form.get("price"))
            original_price = parse_price(
                request.form.get("original_price"), required=False
            )
            if action == "manual_refresh":
                price_id = int(request.form.get("price_id", ""))
                saved_offer = get_saved_price(price_id)
                if not saved_offer:
                    raise ManualPriceError("That saved product could not be found.")
                product_name = saved_offer["product_name"]
                product_url = saved_offer["product_url"]
                store_name = saved_offer["store_name"]
                brand = saved_offer.get("brand")
                image_url = saved_offer.get("image_url")
            else:
                product_name = request.form.get("product_name", "").strip()
                product_url = normalize_product_url(
                    request.form.get("product_url", "")
                )
                store_name = retailer_for_url(product_url)
                brand = request.form.get("brand", "").strip() or None
                raw_image_url = request.form.get("image_url", "").strip()
                image_url = normalize_product_url(raw_image_url) if raw_image_url else None

            saved = save_product_price(
                product_name=product_name,
                product_url=product_url,
                price=price,
                original_price=original_price,
                store_name=store_name,
                brand=brand,
                image_url=image_url,
                price_source="manual",
            )
            flash(
                "Manual price updated."
                if action == "manual_refresh"
                else "Product saved with a manually entered price."
                if not saved["duplicate_url"]
                else "This product URL was already saved; its manual price was updated.",
                "success",
            )
            return redirect(url_for("manual_products"))
        except ManualPriceError as error:
            try:
                pending_store = retailer_for_url(
                    request.form.get("product_url", "")
                )
            except ManualPriceError:
                pending_store = ""
            pending = {
                "action": action,
                "product_name": request.form.get("product_name", ""),
                "product_url": request.form.get("product_url", ""),
                "price_id": request.form.get("price_id", ""),
                "price": request.form.get("price", ""),
                "original_price": request.form.get("original_price", ""),
                "store_name": pending_store,
            }
            return _render_manual_products(pending, str(error))
        except Exception:
            print("Manual product price could not be saved.")
            pending = {
                "action": action,
                "product_name": request.form.get("product_name", ""),
                "product_url": request.form.get("product_url", ""),
                "price_id": request.form.get("price_id", ""),
            }
            return _render_manual_products(
                pending,
                "The product could not be saved. Check the database migration and try again.",
            )

    return _render_manual_products(message="Choose a valid product action.")


@app.route("/api/product-search", methods=["POST"])
def product_search_api():
    """Return provider results as JSON for the Add Product picker."""
    payload = request.get_json(silent=True) or request.form
    query = str(payload.get("query", "")).strip()
    if not query:
        return jsonify({"error": "Enter a product name to search."}), 400
    if len(query) > 200:
        return jsonify({"error": "Search terms must be 200 characters or fewer."}), 400

    results = get_live_products(query)
    provider = results[0].get("search_provider") if results else None
    return jsonify({"products": results, "provider": provider})


@app.route("/api/find-offers", methods=["POST"])
def find_product_offers_api():
    payload = request.get_json(silent=True) or request.form
    try:
        result = find_product_offers(
            str(payload.get("product_url", "")).strip(),
            str(payload.get("product_name", "")).strip(),
            str(payload.get("brand", "")).strip(),
        )
        return jsonify(result)
    except ManualPriceError as error:
        return jsonify({"error": str(error)}), 400
    except Exception:
        logger.exception("Product offer search failed")
        return jsonify({"error": "Product offer search is temporarily unavailable. Please try again later."}), 503


# =========================================================
# USER REGISTRATION
# =========================================================
@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get(
            "confirm_password",
            "",
        )

        if not username or not email or not password:
            flash("All fields are required.", "danger")

            return render_template(
                "register.html",
                username=username,
                email=email,
            )

        if len(password) < 6:
            flash(
                "Password must be at least 6 characters long.",
                "danger",
            )

            return render_template(
                "register.html",
                username=username,
                email=email,
            )

        if password != confirm_password:
            flash("Passwords do not match.", "danger")

            return render_template(
                "register.html",
                username=username,
                email=email,
            )

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        try:
            cursor.execute(
                """
                SELECT user_id
                FROM users
                WHERE email = %s OR username = %s
                """,
                (email, username),
            )

            if cursor.fetchone() is not None:
                flash(
                    "An account with that username or email "
                    "already exists.",
                    "danger",
                )

                return render_template(
                    "register.html",
                    username=username,
                    email=email,
                )

            password_hash = generate_password_hash(password)

            cursor.execute(
                """
                INSERT INTO users
                    (username, email, password_hash)
                VALUES
                    (%s, %s, %s)
                """,
                (username, email, password_hash),
            )

            connection.commit()

        finally:
            cursor.close()
            connection.close()

        flash(
            "Account created successfully! Please log in.",
            "success",
        )

        return redirect(url_for("login"))

    return render_template("register.html")


# =========================================================
# USER LOGIN
# =========================================================
@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not email or not password:
            flash(
                "Please enter both email and password.",
                "danger",
            )

            return render_template(
                "login.html",
                email=email,
            )

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        try:
            cursor.execute(
                """
                SELECT
                    user_id,
                    username,
                    email,
                    password_hash
                FROM users
                WHERE email = %s
                """,
                (email,),
            )

            user = cursor.fetchone()

        finally:
            cursor.close()
            connection.close()

        if (
            user is None
            or not check_password_hash(
                user["password_hash"],
                password,
            )
        ):
            flash("Invalid email or password.", "danger")

            return render_template(
                "login.html",
                email=email,
            )

        session.clear()

        session["user_id"] = user["user_id"]
        session["username"] = user["username"]

        flash(
            f"Welcome back, {user['username']}!",
            "success",
        )

        return redirect(url_for("dashboard"))

    return render_template("login.html")


# =========================================================
# USER LOGOUT
# =========================================================
@app.route("/logout")
def logout():
    session.clear()

    flash("You have been logged out.", "info")

    return redirect(url_for("login"))


from services.price_alert_service import (
    PriceAlertError,
    create_price_alert,
    delete_price_alert,
    list_user_alerts,
)


from services.market_intelligence_service import collect_market_intelligence
from services.ai_market_analysis_service import analyze_market_intelligence
from services.hybrid_price_prediction_service import generate_hybrid_predictions


@app.route("/api/products/<int:product_id>/market-intelligence", methods=["GET"])
def api_product_market_intelligence(product_id):
    """Return market intelligence records, AI analysis, and hybrid predictions for a product."""
    if product_id <= 0:
        return jsonify({"error": "Invalid product_id"}), 400
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT product_id, product_name FROM products WHERE product_id = %s", (product_id,))
        product = cursor.fetchone()
        if not product:
            return jsonify({"error": "Product not found"}), 404
        cursor.execute(
            "SELECT MIN(price) AS current_price FROM product_prices WHERE product_id = %s",
            (product_id,),
        )
        price_row = cursor.fetchone() or {}
        current_price = price_row.get("current_price")
    finally:
        cursor.close()
        conn.close()

    records = collect_market_intelligence(product_id, product["product_name"])
    analysis = analyze_market_intelligence(product_id, product["product_name"], records)
    predictions = generate_hybrid_predictions(
        product_id,
        current_price,
        market_analysis=analysis,
        records_count=len(records),
    )
    return jsonify({
        "product_id": product_id,
        "product_name": product["product_name"],
        "records_count": len(records),
        "records": records[:5],
        "analysis": analysis,
        "predictions": [
            {
                **p,
                "current_price": str(p["current_price"]) if p["current_price"] is not None else None,
                "predicted_price": str(p["predicted_price"]) if p["predicted_price"] is not None else None,
                "lower_bound": str(p["lower_bound"]) if p["lower_bound"] is not None else None,
                "upper_bound": str(p["upper_bound"]) if p["upper_bound"] is not None else None,
            }
            for p in predictions
        ],
    })


# =========================================================
# USER DASHBOARD & PRICE ALERTS
# =========================================================
@app.route("/dashboard")
@login_required
def dashboard():
    alerts = list_user_alerts(session.get("user_id"))
    return render_template(
        "dashboard.html",
        username=session.get("username"),
        alerts=alerts,
    )


@app.route("/alerts/create", methods=["POST"])
@login_required
def create_alert_route():
    product_id = request.form.get("product_id", type=int)
    target_price = request.form.get("target_price")
    next_url = request.form.get("next")
    try:
        result = create_price_alert(session.get("user_id"), product_id, target_price)
        if result["created"]:
            flash("Price alert created! We will notify you when the price drops.", "success")
        else:
            flash("An identical active price alert already exists.", "info")
    except PriceAlertError as exc:
        flash(str(exc), "warning")
    if next_url and next_url.startswith("/"):
        return redirect(next_url)
    if product_id:
        return redirect(url_for("product_details", product_id=product_id))
    return redirect(url_for("dashboard"))


@app.route("/alerts/<int:alert_id>/delete", methods=["POST"])
@login_required
def delete_alert_route(alert_id):
    deleted = delete_price_alert(session.get("user_id"), alert_id)
    if deleted:
        flash("Price alert removed.", "success")
    else:
        flash("Price alert not found.", "warning")
    return redirect(url_for("dashboard"))


# =========================================================
# RUN FLASK APPLICATION
# =========================================================
if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
    )
