"""Manual price tracking with opt-in, policy-approved page extraction."""

import json
import re
import time
import ipaddress
from decimal import Decimal, InvalidOperation
from threading import Lock
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from database import get_db_connection


# Add a hostname here only after confirming that automated access is permitted.
# Amazon, Flipkart, and AJIO intentionally remain disabled.
AUTO_FETCH_ALLOWED_HOSTS = frozenset()
REQUEST_TIMEOUT = (3, 8)  # connect timeout, response timeout (seconds)
MAX_PAGE_BYTES = 2_000_000
MIN_SECONDS_BETWEEN_HOST_REQUESTS = 30
USER_AGENT = "PriceMindAI/1.0 (user-initiated product price lookup)"

SUPPORTED_RETAILERS = {
    "amazon.in": "Amazon",
    "flipkart.com": "Flipkart",
    "ajio.com": "AJIO",
    "croma.com": "Croma",
    "reliancedigital.in": "Reliance Digital",
    "vijaysales.com": "Vijay Sales",
    "poorvika.com": "Poorvika",
    "tatacliq.com": "Tata CLiQ",
}

_last_host_request = {}
_request_lock = Lock()


class ManualPriceError(ValueError):
    """An expected validation or page-fetch failure suitable for the UI."""


def normalize_product_url(value):
    """Accept a normal public web URL and remove its fragment."""

    if not isinstance(value, str) or len(value.strip()) > 500:
        raise ManualPriceError("Enter a valid product page URL.")

    value = value.strip()
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ManualPriceError("Enter a valid product page URL.") from error

    if hostname:
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            raise ManualPriceError("Use a retailer website domain, not an IP address.")

    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not hostname
        or parsed.username
        or parsed.password
    ):
        raise ManualPriceError("Use a full http:// or https:// product page URL.")

    try:
        host = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise ManualPriceError("Enter a valid retailer website URL.") from error
    if port not in {None, 80, 443}:
        raise ManualPriceError("Product URLs must use the standard web port.")
    netloc = host
    if port and not (parsed.scheme.lower() == "https" and port == 443) and not (
        parsed.scheme.lower() == "http" and port == 80
    ):
        netloc = f"{host}:{port}"

    return urlunsplit(
        (parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, "")
    )


def retailer_for_url(product_url):
    """Return a friendly retailer name, or a title-cased hostname."""

    host = urlsplit(normalize_product_url(product_url)).hostname or ""
    host = host.removeprefix("www.").lower()
    for domain, name in SUPPORTED_RETAILERS.items():
        if host == domain or host.endswith("." + domain):
            return name
    return host.split(":", 1)[0].replace("-", " ").title()[:100]


def _validate_product_name(value):
    name = str(value or "").strip()
    if not name:
        raise ManualPriceError("Enter a product name.")
    if len(name) > 255:
        raise ManualPriceError("Product name must be 255 characters or fewer.")
    return name


def parse_price(value, *, required=True):
    """Convert a price to a positive Decimal suitable for MySQL DECIMAL."""

    if value is None or isinstance(value, bool):
        if required:
            raise ManualPriceError("Enter a valid price greater than zero.")
        return None

    text = str(value).strip().replace(",", "")
    match = re.search(r"\d+(?:\.\d{1,2})?", text)
    try:
        price = Decimal(match.group(0)) if match else Decimal("NaN")
    except (InvalidOperation, ValueError):
        price = Decimal("NaN")

    if not price.is_finite() or price <= 0 or price > Decimal("99999999.99"):
        if required:
            raise ManualPriceError("Enter a valid price greater than zero.")
        return None

    return price.quantize(Decimal("0.01"))


def _robots_allow_request(product_url, host):
    robots_url = f"{urlsplit(product_url).scheme}://{host}/robots.txt"
    try:
        with requests.get(
            robots_url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=False,
            stream=True,
        ) as response:
            status_code = response.status_code
            robots_text = (
                _read_limited_response(response).decode("utf-8", errors="replace")
                if status_code == 200
                else ""
            )
    except requests.RequestException as error:
        raise ManualPriceError(
            "Could not check this retailer's robots.txt. Enter the price manually."
        ) from error

    if status_code == 404:
        return True
    if status_code != 200:
        return False

    parser = RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(robots_text.splitlines())
    return parser.can_fetch(USER_AGENT, product_url)


def _reserve_host_request(host):
    now = time.monotonic()
    with _request_lock:
        last_request = _last_host_request.get(host)
        if last_request and now - last_request < MIN_SECONDS_BETWEEN_HOST_REQUESTS:
            raise ManualPriceError(
                "Please wait before refreshing another product from this retailer. "
                "You can enter the price manually now."
            )
        _last_host_request[host] = now


def _read_limited_response(response):
    chunks = []
    size = 0
    for chunk in response.iter_content(chunk_size=65536):
        if not chunk:
            continue
        size += len(chunk)
        if size > MAX_PAGE_BYTES:
            raise ManualPriceError(
                "This product page is too large to inspect safely. Enter the price manually."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_product_details(product_url, expected_name=""):
    """Fetch and parse JSON-LD only for explicitly approved hostnames."""

    product_url = normalize_product_url(product_url)
    host = urlsplit(product_url).hostname.lower()
    retailer = retailer_for_url(product_url)

    if host not in AUTO_FETCH_ALLOWED_HOSTS:
        raise ManualPriceError(
            f"Automatic extraction is not enabled for {retailer}. "
            "Enter the current price manually."
        )

    _reserve_host_request(host)
    if not _robots_allow_request(product_url, host):
        raise ManualPriceError(
            "This retailer's robots.txt does not allow this request. "
            "Enter the current price manually."
        )

    try:
        with requests.get(
            product_url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=False,
            stream=True,
        ) as response:
            if response.status_code in {401, 403, 429}:
                raise ManualPriceError(
                    "The retailer blocked or rate-limited this request. "
                    "Enter the current price manually."
                )
            if response.status_code != 200:
                raise ManualPriceError(
                    f"The retailer returned HTTP {response.status_code}. "
                    "Enter the current price manually."
                )
            content_type = response.headers.get("Content-Type", "").lower()
            if "html" not in content_type:
                raise ManualPriceError(
                    "This URL did not return a product page. Enter the price manually."
                )
            html = _read_limited_response(response)
    except requests.Timeout as error:
        raise ManualPriceError(
            "The retailer took too long to respond. Enter the price manually."
        ) from error
    except requests.RequestException as error:
        raise ManualPriceError(
            "Could not reach the retailer. Enter the price manually."
        ) from error

    details = parse_product_json_ld(html)
    if not details:
        raise ManualPriceError(
            "No usable product price was found on this page. Enter the price manually."
        )

    details["product_url"] = product_url
    details["store_name"] = retailer
    details["price"] = parse_price(details.get("price"))
    details["original_price"] = parse_price(
        details.get("original_price"), required=False
    )
    details["product_name"] = _validate_product_name(details.get("product_name"))
    expected_name = _validate_product_name(expected_name or details["product_name"])
    expected_terms = set(re.findall(r"[a-z0-9]+", expected_name.lower()))
    extracted_terms = set(
        re.findall(r"[a-z0-9]+", details["product_name"].lower())
    )
    expected_terms.difference_update({"the", "and", "for", "with", "new"})
    if expected_terms and not expected_terms.intersection(extracted_terms):
        raise ManualPriceError(
            "The product name on this page does not match your search. "
            "Check the URL or enter the price manually."
        )
    return details


def _walk_json_ld(value):
    if isinstance(value, list):
        for item in value:
            yield from _walk_json_ld(item)
    elif isinstance(value, dict):
        yield value
        graph = value.get("@graph")
        if graph is not None:
            yield from _walk_json_ld(graph)


def _as_list(value):
    return value if isinstance(value, list) else [value]


def _schema_name(value):
    if isinstance(value, dict):
        return value.get("name")
    return value if isinstance(value, str) else None


def _extract_offer_price(offer):
    if not isinstance(offer, dict):
        return None, None

    price = offer.get("price") or offer.get("lowPrice")
    original_price = offer.get("listPrice") or offer.get("wasPrice")
    specifications = offer.get("priceSpecification")
    for specification in _as_list(specifications):
        if not isinstance(specification, dict):
            continue
        kind = str(specification.get("priceType", "")).lower()
        if any(word in kind for word in ("list", "strike", "reference")):
            original_price = original_price or specification.get("price")
        else:
            price = price or specification.get("price")
    return price, original_price


def parse_product_json_ld(html):
    """Return name, brand, prices, and image from Product/Offer JSON-LD."""

    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue

        for item in _walk_json_ld(data):
            item_types = _as_list(item.get("@type", []))
            if not any(str(item_type).lower().endswith("product") for item_type in item_types):
                continue

            offers = _as_list(item.get("offers"))
            for offer in offers:
                price, original_price = _extract_offer_price(offer)
                if price is None:
                    continue

                image = item.get("image")
                if isinstance(image, list):
                    image = image[0] if image else None
                elif isinstance(image, dict):
                    image = image.get("url")

                return {
                    "product_name": item.get("name"),
                    "brand": _schema_name(item.get("brand")),
                    "price": price,
                    "original_price": original_price,
                    "image_url": image,
                }
    return None


def save_product_price(
    *,
    product_name,
    product_url,
    price,
    store_name=None,
    brand=None,
    original_price=None,
    image_url=None,
    price_source="manual",
):
    """Insert or update an offer, reusing the existing product/store tables."""

    product_name = _validate_product_name(product_name)
    product_url = normalize_product_url(product_url)
    price = parse_price(price)
    original_price = parse_price(original_price, required=False)
    if original_price is not None and original_price <= price:
        original_price = None
    store_name = (store_name or retailer_for_url(product_url)).strip()[:100]
    if price_source not in {"manual", "automatic", "google_search", "datablue"}:
        raise ManualPriceError("Price source is not supported.")

    parsed = urlsplit(product_url)
    website_url = f"{parsed.scheme}://{parsed.netloc}/"[:255]
    brand = str(brand).strip()[:100] if brand else None
    if image_url and len(str(image_url)) > 500:
        image_url = None

    connection = get_db_connection()
    cursor = None
    try:
        connection.autocommit = False
        cursor = connection.cursor(dictionary=True)

        # An existing URL is updated, never inserted as a duplicate offer.
        cursor.execute(
            """
            SELECT price_id, product_id, store_id, price, original_price
            FROM product_prices
            WHERE product_url = %s
            LIMIT 1
            FOR UPDATE
            """,
            (product_url,),
        )
        existing_offer = cursor.fetchone()
        previous_price = None
        previous_original_price = None

        if existing_offer:
            price_id = existing_offer["price_id"]
            product_id = existing_offer["product_id"]
            store_id = existing_offer["store_id"]
            if existing_offer.get("price") is not None:
                previous_price = Decimal(str(existing_offer["price"]))
            if existing_offer.get("original_price") is not None:
                previous_original_price = Decimal(str(existing_offer["original_price"]))
            cursor.execute(
                """
                UPDATE products
                SET product_name = %s,
                    brand = COALESCE(%s, brand),
                    image_url = COALESCE(%s, image_url)
                WHERE product_id = %s
                """,
                (product_name, brand, image_url, product_id),
            )
            cursor.execute(
                """
                UPDATE product_prices
                SET price = %s, original_price = %s, price_source = %s
                WHERE price_id = %s
                """,
                (str(price), str(original_price) if original_price else None,
                 price_source, price_id),
            )
        else:
            cursor.execute(
                """
                SELECT product_id
                FROM products
                WHERE LOWER(product_name) = LOWER(%s)
                  AND LOWER(COALESCE(brand, '')) = LOWER(%s)
                LIMIT 1
                """,
                (product_name, brand or ""),
            )
            product = cursor.fetchone()
            if product:
                product_id = product["product_id"]
                cursor.execute(
                    """
                    UPDATE products
                    SET image_url = COALESCE(%s, image_url)
                    WHERE product_id = %s
                    """,
                    (image_url, product_id),
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO products (product_name, brand, image_url)
                    VALUES (%s, %s, %s)
                    """,
                    (product_name, brand, image_url),
                )
                product_id = cursor.lastrowid

            cursor.execute(
                "SELECT store_id FROM stores WHERE store_name = %s LIMIT 1",
                (store_name,),
            )
            store = cursor.fetchone()
            if store:
                store_id = store["store_id"]
            else:
                cursor.execute(
                    "INSERT INTO stores (store_name, website_url) VALUES (%s, %s)",
                    (store_name, website_url),
                )
                store_id = cursor.lastrowid

            # Keep one current offer for a product at a given retailer.
            cursor.execute(
                """
                SELECT price_id, price, original_price FROM product_prices
                WHERE product_id = %s AND store_id = %s
                LIMIT 1 FOR UPDATE
                """,
                (product_id, store_id),
            )
            same_retailer_offer = cursor.fetchone()
            if same_retailer_offer:
                price_id = same_retailer_offer["price_id"]
                if same_retailer_offer.get("price") is not None:
                    previous_price = Decimal(str(same_retailer_offer["price"]))
                if same_retailer_offer.get("original_price") is not None:
                    previous_original_price = Decimal(
                        str(same_retailer_offer["original_price"])
                    )
                cursor.execute(
                    """
                    UPDATE product_prices
                    SET price = %s, original_price = %s, product_url = %s,
                        price_source = %s
                    WHERE price_id = %s
                    """,
                    (str(price), str(original_price) if original_price else None,
                     product_url, price_source, price_id),
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO product_prices
                        (product_id, store_id, price, original_price,
                         product_url, price_source)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (product_id, store_id, str(price),
                     str(original_price) if original_price else None,
                     product_url, price_source),
                )
                price_id = cursor.lastrowid

        original_price_changed = (
            previous_original_price != original_price
        )
        if (
            previous_price is None
            or previous_price != price
            or original_price_changed
        ):
            cursor.execute(
                """
                INSERT INTO price_history
                    (product_id, store_id, price, original_price, tracking_source)
                VALUES (%s, %s, %s, %s, 'manual')
                """,
                (
                    product_id,
                    store_id,
                    str(price),
                    str(original_price) if original_price is not None else None,
                ),
            )
        connection.commit()
        return {"price_id": price_id, "product_id": product_id,
                "duplicate_url": bool(existing_offer)}
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def list_saved_prices():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT pp.price_id, pp.product_id, p.product_name, p.brand,
                   p.image_url, pp.price, pp.original_price, pp.product_url,
                   pp.price_source, pp.last_updated, s.store_name
            FROM product_prices pp
            JOIN products p ON p.product_id = pp.product_id
            JOIN stores s ON s.store_id = pp.store_id
            WHERE pp.product_url IS NOT NULL
            ORDER BY pp.last_updated DESC
            """
        )
        return cursor.fetchall()
    finally:
        cursor.close()
        connection.close()


def get_saved_price(price_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT pp.price_id, pp.product_id, pp.store_id, p.product_name,
                   p.brand, p.image_url, pp.price, pp.original_price,
                   pp.product_url, pp.price_source, s.store_name
            FROM product_prices pp
            JOIN products p ON p.product_id = pp.product_id
            JOIN stores s ON s.store_id = pp.store_id
            WHERE pp.price_id = %s
            LIMIT 1
            """,
            (price_id,),
        )
        return cursor.fetchone()
    finally:
        cursor.close()
        connection.close()


def save_product_without_price(*, product_name, image_url=None, brand=None):
    """Save a catalog product when no retailer offer or price is available."""
    product_name = _validate_product_name(product_name)
    brand = str(brand).strip()[:100] if brand else None
    if image_url and len(str(image_url)) > 500:
        image_url = None
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT product_id FROM products
               WHERE LOWER(product_name) = LOWER(%s)
                 AND LOWER(COALESCE(brand, '')) = LOWER(%s) LIMIT 1""",
            (product_name, brand or ""),
        )
        existing = cursor.fetchone()
        if existing:
            cursor.execute(
                """UPDATE products SET image_url = COALESCE(%s, image_url),
                   brand = COALESCE(%s, brand)
                   WHERE product_id = %s""",
                (image_url, brand, existing["product_id"]),
            )
            product_id = existing["product_id"]
        else:
            cursor.execute(
                "INSERT INTO products (product_name, brand, image_url) VALUES (%s, %s, %s)",
                (product_name, brand, image_url),
            )
            product_id = cursor.lastrowid
        connection.commit()
        return {"product_id": product_id, "duplicate": bool(existing)}
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
        connection.close()
