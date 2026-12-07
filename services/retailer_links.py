"""Validation, normalization, and de-duplication for retailer URLs."""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_TRACKING_KEYS = {
    "aff_platform", "affiliate", "affiliate_id", "affextparam", "affextparam1",
    "affid", "ascsubtag", "campaign", "campaignid", "click_id", "clickid",
    "cmpid", "creative", "creativeasin", "dclid", "fb_action_ids",
    "fb_action_types", "fbclid", "gad_campaignid", "gad_source", "gclid",
    "gclsrc", "gbraid", "linkcode", "msclkid", "otracker", "ref", "ref_",
    "referral", "referrer", "srsltid", "tag", "trackingid", "trk", "wbraid",
    "yclid", "utm_campaign", "utm_content", "utm_medium", "utm_source", "utm_term",
}


def normalize_retailer_url(value):
    """Return a safe canonical HTTP(S) URL, or None for malformed/unsafe input.

    Known tracking parameters and fragments are removed. Other query parameters
    are retained because retailers often use them to identify the product or
    variant being purchased.
    """
    if not isinstance(value, str):
        return None
    value = value.strip().rstrip(".,);]}")
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        if host.startswith("www."):
            host = host[4:]
        port = parsed.port
        netloc = host
        if port and not ((parsed.scheme.lower() == "http" and port == 80) or (parsed.scheme.lower() == "https" and port == 443)):
            netloc = f"{host}:{port}"
        query_items = [
            (key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
            if key.casefold() not in _TRACKING_KEYS and not key.casefold().startswith("utm_")
        ]
        query_items.sort(key=lambda pair: pair[0].casefold())
        path = parsed.path or "/"
        if path != "/":
            path = path.rstrip("/") or "/"
        return urlunsplit((parsed.scheme.lower(), netloc, path, urlencode(query_items, doseq=True), parsed.fragment))
    except (ValueError, UnicodeError):
        return None


def unique_retailer_urls(values, *, exclude=()):
    """Canonicalize a URL sequence and preserve its first unique destinations."""
    seen = {url for value in exclude if (url := normalize_retailer_url(value))}
    result = []
    for value in values or ():
        url = normalize_retailer_url(value)
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result
