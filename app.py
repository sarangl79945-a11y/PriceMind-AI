
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps
from threading import Lock

from dotenv import load_dotenv
from flask import (
    Flask,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import get_db_connection
from services.datablue_service import DataBlueService
from services.manual_price_service import (
    ManualPriceError,
    fetch_product_details,
    get_saved_price,
    list_saved_prices,
    normalize_product_url,
    parse_price,
    retailer_for_url,
    save_product_price,
)

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-key-change-me")

LIVE_SEARCH_CACHE_TTL = 60
_live_search_cache = {}
_live_search_cache_lock = Lock()


def get_live_products(search_query):
    """Get live retailer results concurrently, caching them for 60 seconds."""

    cache_key = " ".join(search_query.casefold().split())
    now = time.monotonic()

    with _live_search_cache_lock:
        cached = _live_search_cache.get(cache_key)
        if cached and cached[0] > now:
            return [dict(product) for product in cached[1]]
        _live_search_cache.pop(cache_key, None)

    data_blue = DataBlueService()
    retailer_searches = (
        data_blue.search_amazon,
        data_blue.search_flipkart,
        data_blue.search_ajio,
    )
    live_products = []

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(search, search_query, limit=5)
            for search in retailer_searches
        ]
        for future in as_completed(futures):
            try:
                live_products.extend(future.result())
            except Exception:
                print("A live retailer search failed; continuing with other results.")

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
@app.route("/search", methods=["POST"])
def search_products():
    search_query = request.form.get("query", "").strip()

    if not search_query:
        return render_template(
            "search_results.html",
            products=[],
            search_query="",
            message="Please enter a product name.",
        )

    # -----------------------------------------------------
    # 1. Search existing products in MySQL
    # -----------------------------------------------------
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    try:
        sql = """
            SELECT
                p.product_id,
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

    finally:
        cursor.close()
        connection.close()

    # -----------------------------------------------------
    # 2. Search live Amazon, Flipkart, and AJIO products.
    # -----------------------------------------------------
    live_products = get_live_products(search_query)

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

    # -----------------------------------------------------
    # 4. Combine database and live retailer results
    # -----------------------------------------------------
    products = database_products + relevant_products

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
            "from your database and live retailer search."
        )
    else:
        message = (
            "No matching products found. "
            "Try another product name."
        )

    return render_template(
        "search_results.html",
        products=products,
        search_query=search_query,
        message=message,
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


@app.route("/manual-products", methods=["GET", "POST"])
def manual_products():
    """Add a product URL, save a manual price, or refresh a saved offer."""

    if request.method == "GET":
        return _render_manual_products()

    action = request.form.get("action", "add")

    if action in {"add", "refresh"}:
        saved_offer = None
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
                product_url = normalize_product_url(
                    request.form.get("product_url", "")
                )
                if not product_name:
                    raise ManualPriceError("Enter a product name.")

            details = fetch_product_details(product_url, product_name)
            saved = save_product_price(
                product_name=details["product_name"],
                brand=details.get("brand") or (saved_offer or {}).get("brand"),
                price=details["price"],
                original_price=details.get("original_price"),
                product_url=product_url,
                image_url=details.get("image_url") or (saved_offer or {}).get("image_url"),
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
                        "product_name": request.form.get("product_name", "").strip(),
                        "product_url": product_url,
                        "store_name": retailer_for_url(product_url),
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
                brand = None
                image_url = None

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
