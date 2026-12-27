"""Multi-provider live product search orchestration, caching, and health tracking."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

from services.google_search_service import (
    GoogleSearchConfigurationError,
    GoogleSearchError,
)

logger = logging.getLogger(__name__)

QUOTA_COOLDOWN_SECONDS = 300
_HEALTH_LOCK = Lock()
_PROVIDER_HEALTH = {
    "google_search": {
        "provider": "Google Search",
        "requests": 0,
        "successes": 0,
        "failures": 0,
        "quota_exhausted_until": 0.0,
        "last_error": None,
        "last_success_at": None,
        "last_error_at": None,
    },
    "datablue": {
        "provider": "DataBlue",
        "requests": 0,
        "successes": 0,
        "failures": 0,
        "quota_exhausted_until": 0.0,
        "last_error": None,
        "last_success_at": None,
        "last_error_at": None,
    },
}
_CACHE_STATS = {"hits": 0, "misses": 0}


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _looks_like_quota_error(message):
    text = str(message or "").casefold()
    return any(
        token in text
        for token in ("rate limit", "quota", "credit", "429", "402", "limit exceeded")
    )


def _record_success(provider_key):
    with _HEALTH_LOCK:
        entry = _PROVIDER_HEALTH[provider_key]
        entry["requests"] += 1
        entry["successes"] += 1
        entry["quota_exhausted_until"] = 0.0
        entry["last_success_at"] = _now_iso()


def _record_failure(provider_key, message, *, quota=False):
    with _HEALTH_LOCK:
        entry = _PROVIDER_HEALTH[provider_key]
        entry["requests"] += 1
        entry["failures"] += 1
        entry["last_error"] = str(message)[:200]
        entry["last_error_at"] = _now_iso()
        if quota or _looks_like_quota_error(message):
            entry["quota_exhausted_until"] = time.monotonic() + QUOTA_COOLDOWN_SECONDS


def _in_quota_cooldown(provider_key):
    with _HEALTH_LOCK:
        until = _PROVIDER_HEALTH[provider_key]["quota_exhausted_until"]
        return until > time.monotonic()


def get_provider_health_snapshot():
    """Return a credential-free snapshot of provider and cache health."""
    now = time.monotonic()
    with _HEALTH_LOCK:
        providers = {}
        for key, entry in _PROVIDER_HEALTH.items():
            cooldown_remaining = max(0, int(entry["quota_exhausted_until"] - now))
            status = "quota_cooldown" if cooldown_remaining > 0 else (
                "degraded"
                if entry["failures"] > 0 and entry["last_error_at"] and (
                    not entry["last_success_at"] or entry["last_error_at"] > entry["last_success_at"]
                )
                else "healthy"
            )
            providers[key] = {
                "provider": entry["provider"],
                "status": status,
                "requests": entry["requests"],
                "successes": entry["successes"],
                "failures": entry["failures"],
                "cooldown_seconds_remaining": cooldown_remaining,
                "last_error": entry["last_error"],
                "last_success_at": entry["last_success_at"],
                "last_error_at": entry["last_error_at"],
            }
        return {
            "providers": providers,
            "cache": dict(_CACHE_STATS),
        }


def reset_provider_health():
    """Reset in-memory health counters (intended for unit tests)."""
    with _HEALTH_LOCK:
        for entry in _PROVIDER_HEALTH.values():
            entry["requests"] = 0
            entry["successes"] = 0
            entry["failures"] = 0
            entry["quota_exhausted_until"] = 0.0
            entry["last_error"] = None
            entry["last_success_at"] = None
            entry["last_error_at"] = None
        _CACHE_STATS["hits"] = 0
        _CACHE_STATS["misses"] = 0


def fetch_live_products(
    search_query,
    *,
    force_datablue=False,
    google_service_factory,
    datablue_service_factory,
    cache,
    cache_lock,
    cache_ttl=60,
):
    """Search Google first and fall back to DataBlue with caching and quota guards."""
    cache_key = " ".join(search_query.casefold().split())
    cache_key = f"{cache_key}|datablue" if force_datablue else cache_key
    now = time.monotonic()

    with cache_lock:
        cached = cache.get(cache_key)
        if cached and cached[0] > now:
            with _HEALTH_LOCK:
                _CACHE_STATS["hits"] += 1
            return [dict(product) for product in cached[1]]
        cache.pop(cache_key, None)

    with _HEALTH_LOCK:
        _CACHE_STATS["misses"] += 1

    live_products, provider = [], None
    if not force_datablue and not _in_quota_cooldown("google_search"):
        try:
            live_products = google_service_factory().search_products(search_query)
            provider = "Google Search" if live_products else None
            _record_success("google_search")
        except GoogleSearchConfigurationError as error:
            logger.error("Google Search configuration issue: %s", error)
            _record_failure("google_search", str(error))
            live_products, provider = [], None
        except GoogleSearchError as error:
            logger.warning("Google Search unavailable: %s", error)
            _record_failure("google_search", str(error))
            live_products, provider = [], None
        except Exception as error:
            logger.exception("Unexpected Google Search failure")
            _record_failure("google_search", type(error).__name__)
            live_products, provider = [], None

    if not live_products and not _in_quota_cooldown("datablue"):
        logger.info("Google Search had no usable results; attempting DataBlue backup.")
        data_blue = datablue_service_factory()
        retailer_searches = (
            data_blue.search_amazon,
            data_blue.search_flipkart,
            data_blue.search_ajio,
        )
        had_error = False
        had_quota = False
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [
                executor.submit(search, search_query, limit=5)
                for search in retailer_searches
            ]
            for future in as_completed(futures):
                try:
                    live_products.extend(future.result())
                except Exception as error:
                    had_error = True
                    if _looks_like_quota_error(error):
                        had_quota = True
                    logger.exception("A DataBlue retailer search failed")
        if live_products:
            provider = "DataBlue Backup"
            _record_success("datablue")
        elif had_error:
            _record_failure("datablue", "DataBlue retailer search failed", quota=had_quota)
        else:
            _record_success("datablue")

    collected_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    for product in live_products:
        product["search_provider"] = provider
        if product.get("last_updated") is None:
            product["last_updated"] = collected_at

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

    with cache_lock:
        expired_keys = [
            key
            for key, (expires_at, _) in cache.items()
            if expires_at <= time.monotonic()
        ]
        for key in expired_keys:
            cache.pop(key, None)
        cache[cache_key] = (
            time.monotonic() + cache_ttl,
            [dict(product) for product in live_products],
        )

    return live_products
