import os, json, datetime, hashlib, hmac, base64, requests
from urllib.parse import quote
from dotenv import load_dotenv

# Load AWS PA‑API credentials from .env (do NOT commit these values)
load_dotenv('C:/PriceMind_AI/.env')

ACCESS_KEY = os.getenv('AMAZON_ACCESS_KEY_ID')
SECRET_KEY = os.getenv('AMAZON_SECRET_ACCESS_KEY')
ASSOC_TAG = os.getenv('AMAZON_ASSOCIATE_TAG')

if not ACCESS_KEY or not SECRET_KEY or not ASSOC_TAG:
    print('Error: Amazon PA‑API credentials not found in .env')
    raise SystemExit(1)

# Amazon PA‑API endpoint for India
HOST = 'webservices.amazon.in'
ENDPOINT = f'https://{HOST}/paapi5/searchitems'
REGION = 'us-east-1'  # signing region (PA‑API always uses us-east-1)

def sign(payload, timestamp):
    """Create the AWS 4‑HMAC signature required by PA‑API.
    This follows the procedure described in Amazon’s documentation.
    """
    algorithm = 'AWS4-HMAC-SHA256'
    credential_scope = f'{timestamp[:8]}/aws4_request'
    # ---- canonical request ----
    canonical_uri = '/paapi5/searchitems'
    canonical_querystring = ''
    canonical_headers = f'content-type:application/json\nhost:{HOST}\n'
    signed_headers = 'content-type;host'
    payload_hash = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    canonical_request = f'POST\n{canonical_uri}\n{canonical_querystring}\n{canonical_headers}\n{signed_headers}\n{payload_hash}'
    # ---- string to sign ----
    string_to_sign = f'{algorithm}\n{timestamp}\n{credential_scope}\n{hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()}'
    # ---- signing key ----
    def sign_key(key, msg):
        return hmac.new(key, msg.encode('utf-8'), hashlib.sha256).digest()
    k_date = sign_key(('AWS4' + SECRET_KEY).encode('utf-8'), timestamp[:8])
    k_region = sign_key(k_date, REGION)
    k_service = sign_key(k_region, 'execute-api')
    k_signing = sign_key(k_service, 'aws4_request')
    signature = hmac.new(k_signing, string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()
    authorization_header = (f'{algorithm} Credential={ACCESS_KEY}/{credential_scope}, '
                            f'SignedHeaders={signed_headers}, Signature={signature}')
    return authorization_header

def search_items(keywords, item_page=1, item_count=10):
    """Search Amazon India for the given keywords.
    Returns a tuple: (list_of_items, error_message).
    Each item is a dict with keys: asin, title, price, url, image, brand, category (if available).
    """
    payload = {
        "PartnerTag": ASSOC_TAG,
        "PartnerType": "Associates",
        "Keywords": keywords,
        "Marketplace": "www.amazon.in",
        "ItemCount": item_count,
        "Resources": [
            "ItemInfo.Title",
            "Offers.Listings.Price",
            "Images.Primary.Medium",
            "ItemInfo.ByLineInfo",
            "ItemInfo.ProductInfo",
            "ItemInfo.Classifications"
        ],
        "ItemPage": item_page
    }
    body = json.dumps(payload)
    now = datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Host": HOST,
        "X-Amz-Date": now,
        "X-Amz-Target": "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems",
        "Authorization": sign(body, now)
    }
    try:
        response = requests.post(ENDPOINT, data=body, headers=headers, timeout=15)
    except Exception as e:
        return None, f'Network error: {e}'
    if response.status_code != 200:
        return None, f'API error {response.status_code}: {response.text}'
    data = response.json()
    # Check for errors returned inside the JSON
    if 'Errors' in data:
        return None, f"API returned errors: {data['Errors']}"
    items = []
    for it in data.get('SearchResult', {}).get('Items', []):
        asin = it.get('ASIN')
        title = it.get('ItemInfo', {}).get('Title', {}).get('DisplayValue')
        brand = it.get('ItemInfo', {}).get('ByLineInfo', {}).get('Brand', {}).get('DisplayValue')
        # price may be missing if the item is out of stock
        price_info = it.get('Offers', {}).get('Listings', [{}])[0].get('Price', {})
        price = price_info.get('Amount')
        currency = price_info.get('Currency')
        url = it.get('DetailPageURL')
        image = it.get('Images', {}).get('Primary', {}).get('Medium', {}).get('URL')
        # category (optional) – Amazon puts this under Classification
        category = None
        classifications = it.get('ItemInfo', {}).get('Classifications', {})
        if isinstance(classifications, dict):
            category = classifications.get('ProductGroup', {}).get('DisplayValue')
        items.append({
            "asin": asin,
            "title": title,
            "brand": brand,
            "price": price,
            "currency": currency,
            "url": url,
            "image": image,
            "category": category
        })
    return items, None

if __name__ == '__main__':
    # Simple test: search for "smartphone"
    results, err = search_items('smartphone', item_page=1, item_count=5)
    if err:
        print('Error:', err)
    else:
        print('Found', len(results), 'items:')
        print(json.dumps(results, indent=2, ensure_ascii=False))
