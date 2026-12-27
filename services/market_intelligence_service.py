"""Collect and score product-specific market intelligence from free public RSS feeds."""

import hashlib
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

_SIGNAL_KEYWORDS = {
    "launch": ("launch", "successor", "next gen", "upcoming", "unveil", "announce", "new model"),
    "sale": ("sale", "festival", "diwali", "prime day", "big billion", "freedom sale", "black friday"),
    "promotion": ("discount", "offer", "cashback", "bank offer", "price drop", "deal", "coupon"),
    "demand": ("out of stock", "shortage", "high demand", "restock", "discontinued", "supply"),
}

_SOURCE_RELIABILITY = {
    "gadgets360": 0.85,
    "91mobiles": 0.80,
    "smartprix": 0.80,
    "mint": 0.85,
    "economic times": 0.85,
    "reuters": 0.90,
}


def classify_signal(text):
    """Classify market intelligence text into launch, sale, promotion, demand, or general."""
    lowered = str(text or "").casefold()
    for category, keywords in _SIGNAL_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            return category
    return "general"


def score_relevance(product_name, title):
    """Compute token-overlap relevance score between product_name and article title."""
    prod_tokens = set(re.findall(r"[a-z0-9]+", str(product_name or "").casefold()))
    title_tokens = set(re.findall(r"[a-z0-9]+", str(title or "").casefold()))
    if not prod_tokens or not title_tokens:
        return 0.0
    overlap = len(prod_tokens & title_tokens)
    return round(min(1.0, overlap / max(1, len(prod_tokens))), 3)


def score_reliability(source_name):
    """Return reliability score in [0.4, 0.9] based on known publisher reputation."""
    lowered = str(source_name or "").casefold()
    for key, score in _SOURCE_RELIABILITY.items():
        if key in lowered:
            return score
    return 0.55


def url_hash(url):
    return hashlib.sha256(str(url or "").strip().encode("utf-8")).hexdigest()


def fetch_google_news_rss(product_name, *, timeout=8, limit=10):
    """Fetch public Google News RSS items for product_name without API keys."""
    query = urllib.parse.quote_plus(f"{product_name} price India")
    rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"
    req = urllib.request.Request(rss_url, headers={"User-Agent": "PriceMindAI/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    items = []
    for item in root.findall("./channel/item")[:limit]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        source_name = (source_el.text if source_el is not None and source_el.text else "Google News").strip()
        if title and link:
            items.append({
                "title": title,
                "source_name": source_name,
                "source_url": link,
                "published_at": pub_date or None,
            })
    return items


def collect_market_intelligence(product_id, product_name, *, fetcher=None):
    """Collect, deduplicate, and score market intelligence records for a product."""
    fetch_fn = fetcher or fetch_google_news_rss
    try:
        raw_items = fetch_fn(product_name)
    except Exception:
        return []

    seen_hashes = set()
    records = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for item in raw_items or []:
        link = str(item.get("source_url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not link or not title:
            continue
        h = url_hash(link)
        if h in seen_hashes:
            continue
        seen_hashes.add(h)

        rel = score_relevance(product_name, title)
        if rel < 0.25:
            continue
        source_name = str(item.get("source_name") or "Public RSS").strip()
        reliability = score_reliability(source_name)
        conf = "high" if (rel >= 0.6 and reliability >= 0.75) else ("medium" if rel >= 0.4 else "low")
        records.append({
            "product_id": product_id,
            "title": title,
            "source_name": source_name,
            "source_url": link,
            "url_hash": h,
            "published_at": item.get("published_at"),
            "collected_at": now_iso,
            "signal_category": classify_signal(title),
            "extracted_summary": title,
            "relevance_score": rel,
            "reliability_score": reliability,
            "confidence_level": conf,
        })
    return records
