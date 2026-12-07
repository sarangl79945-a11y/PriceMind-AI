
import os
import re
import time
import logging
import json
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
from services.price_forecast_service import load_dashboard_forecasts
from services.retailer_links import normalize_retailer_url, unique_retailer_urls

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

    cache_key = " ".join(search_query.casefold().split())
    cache_key = f"{cache_key}|datablue" if force_datablue else cache_key
    now = time.monotonic()

    with _live_search_cache_lock:
        cached = _live_search_cache.get(cache_key)
        if cached and cached[0] > now:
            return [dict(product) for product in cached[1]]
        _live_search_cache.pop(cache_key, None)

    if force_datablue:
        live_products, provider = [], None
    else:
        try:
            live_products = GoogleSearchService().search_products(search_query)
            provider = "Google Search" if live_products else None
        except GoogleSearchConfigurationError as error:
            logger.error("Google Search configuration issue: %s", error)
            live_products, provider = [], None
        except GoogleSearchError as error:
            logger.warning("Google Search unavailable: %s", error)
            live_products, provider = [], None
        except Exception:
            logger.exception("Unexpected Google Search failure")
            live_products, provider = [], None

    if not live_products:
        logger.info("Google Search had no usable results; attempting DataBlue backup.")
        data_blue = DataBlueService()
        retailer_searches = (data_blue.search_amazon, data_blue.search_flipkart, data_blue.search_ajio)
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(search, search_query, limit=5) for search in retailer_searches]
            for future in as_completed(futures):
                try:
                    live_products.extend(future.result())
                except Exception:
                    logger.exception("A DataBlue retailer search failed")
        provider = "DataBlue Backup" if live_products else None
    for product in live_products:
        product["search_provider"] = provider
    deduplicated = []
    seen_products = set()
    for product in live_products:
        product_key = (product.get("product_url") or "").casefold().rstrip("/")
        if not product_key:
            product_key = " ".join((product.get("product_name") or "").casefold().split())
        if product_key and product_key not in seen_products:
            seen_products.add(product_key)
            deduplicated.append(product)
    live_products = deduplicated

    with _live_search_cache_lock:
        expired_keys = [
            key
            for key, (expires_at, _) in _live_search_cache.items()
            if expires_at <= time.monotonic()
        ]
        for key in expired_keys:
            _live_search_cache.pop(key, None)
        _live_search_cache[cache_key] = (
            time.monotonic() + LIVE_SEARCH_CACHE_TTL,
            [dict(product) for product in live_products],
        )

    return live_products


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
    text = re.sub(r"(\d)\s+(gb|tb|mah|mp|hz|inch|inches)\b", r"\1\2", text.casefold())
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


def _group_live_products(items, saved_identities):
    """Group only exact-token live identities; keep conflicting retailer URLs separate."""
    groups = {}
    for item in items or []:
        product = _validated_live_product(item)
        if not product or not product["identity"] or product["identity"] in saved_identities:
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
                            "product_url", "price_source", "last_updated")
            })
        retailer_prices.sort(key=lambda offer: (offer["price"] is None, offer["price"] or Decimal("0")))
        lowest = retailer_prices[0]
        first.update(lowest)
        first["retailer_prices"] = retailer_prices
        cards.append(first)

    return cards


def _live_product_token(product, back_url):
    payload = {
        "product": {key: product.get(key) for key in (
            "product_name", "brand", "category", "image_url", "price", "original_price",
            "discount_percentage", "store_name", "product_url", "price_source", "last_updated",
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
    # 1. Search existing products in MySQL
    # -----------------------------------------------------
    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        sql = """
            SELECT
                p.product_id,
                s.store_id,
                p.product_name,
                p.brand,
                p.category,
                s.store_name,
                pp.price,
                pp.product_url,
                pp.original_price,
                pp.price_source,
                pp.last_updated
            FROM products p
            LEFT JOIN product_prices pp
                ON p.product_id = pp.product_id
            LEFT JOIN stores s
                ON pp.store_id = s.store_id
            WHERE p.product_name LIKE %s
            ORDER BY pp.price ASC
        """

        cursor.execute(sql, ("%" + search_query + "%",))
        database_products = cursor.fetchall()

    except Exception:
        logger.exception("Database product lookup failed")
        database_products = []
    finally:
        if "cursor" in locals():
            cursor.close()
        if "connection" in locals():
            connection.close()

    # -----------------------------------------------------
    # 2. Search live Amazon, Flipkart, and AJIO products.
    # -----------------------------------------------------
    live_products = get_live_products(search_query)
    provider = live_products[0].get("search_provider") if live_products else None

    # -----------------------------------------------------
    # 3. Filter irrelevant live product results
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

    for product in live_products:
        title = product.get("product_name") or ""

        title_terms = re.findall(
            r"[a-z0-9]+",
            title.lower(),
        )

        if phone_search and phone_accessory_terms.intersection(title_terms):
            continue

        # Every meaningful search term must appear
        # in the product title.
        if all(term in title_terms for term in query_terms):
            product["product_id"] = None

            product["category"] = product.get(
                "category",
                "Product",
            )

            relevant_products.append(product)

    # A syntactically valid Google result can still be irrelevant to the user's
    # query. In that case treat Google as having no usable results and retry
    # against DataBlue before rendering the page.
    if provider == "Google Search" and not relevant_products:
        live_products = get_live_products(search_query, force_datablue=True)
        provider = live_products[0].get("search_provider") if live_products else None
        for product in live_products:
            title_terms = re.findall(r"[a-z0-9]+", (product.get("product_name") or "").lower())
            if phone_search and phone_accessory_terms.intersection(title_terms):
                continue
            if all(term in title_terms for term in query_terms):
                product["product_id"] = None
                product["category"] = product.get("category", "Product")
                relevant_products.append(product)

    # -----------------------------------------------------
    # 4. Group saved retailer rows and remove exact live duplicates.
    # -----------------------------------------------------
    database_products = _group_saved_products(database_products)
    saved_identities = {product["identity"] for product in database_products}
    live_products = _group_live_products(relevant_products, saved_identities)
    for product in database_products:
        product["details_url"] = url_for(
            "product_details", product_id=product["product_id"], return_to=back_url
        )
    for product in live_products:
        product["details_url"] = url_for(
            "live_product_details",
            token=_live_product_token(product, back_url),
        )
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


@app.route("/products/<int:product_id>")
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
                SELECT pp.store_id, s.store_name, pp.price, pp.last_updated,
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

    # Keep each retailer's history independent. Never call the service without
    # store_id here, since that would mix separate retailer price series.
    forecast_panels = load_dashboard_forecasts(
        product_id, [offer["store_id"] for offer in offers]
    )
    for offer in offers:
        offer["history"] = analyze_price_history(product_id, offer["store_id"])
        offer["forecasts"] = forecast_panels.get(offer["store_id"], {})
    lowest_offer = _prepare_price_comparison(offers)

    return render_template(
        "product_details.html",
        product=product,
        offers=offers,
        lowest_offer=lowest_offer,
        back_url=_safe_search_return_path(request.args.get("return_to")) or url_for("home"),
        is_live=False,
    )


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
        offers.append(offer)
    lowest_offer = _prepare_price_comparison(offers)

    return render_template(
        "product_details.html",
        product=product,
        offers=offers,
        lowest_offer=lowest_offer,
        back_url=back_url,
        is_live=True,
    )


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


# =========================================================
# USER DASHBOARD
# =========================================================
@app.route("/dashboard")
@login_required
def dashboard():
    return render_template(
        "dashboard.html",
        username=session.get("username"),
    )


# =========================================================
# RUN FLASK APPLICATION
# =========================================================
if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
    )
