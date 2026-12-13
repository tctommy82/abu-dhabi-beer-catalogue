from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "retailers.json"
OUT = ROOT / "catalogue.json"
UA = "AbuDhabiBeerDealRadar/0.3 (public catalogue index)"
TIMEOUT = 25
MAX_PAGES_PER_SOURCE = 30
PRODUCT_PATH = re.compile(r"/(?:product|products|p)/[^/?#]+|/[^/?#]+\.html$|/[^/?#]+(?:-[^/?#]+)+/?$", re.I)
PRICE = re.compile(r"(?:AED|د\.إ\.?|دإ)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.I)
CAN_PACKAGING = re.compile(r"\b(?:cans?|tins?)\b", re.I)
BOTTLE_PACKAGING = re.compile(r"\b(?:glass\s+)?bottles?\b|\b(?:btl|bottling)\b", re.I)
NON_BEER_PRODUCT = re.compile(r"\b(?:cider|hard seltzer|ready[- ]to[- ]drink|rtd)\b", re.I)
AGE_GATE = re.compile(r"website requires you to be 21|please verify your age to view|verify your age to continue|must be 21\+ years as per UAE law to view|kindly confirm if you are 21\+ years of age|confirm if you are 21\+|over 21 to enter", re.I)


def is_can_product(name: str | None, packaging_evidence: str | None = None) -> bool:
    if NON_BEER_PRODUCT.search(name or ""):
        return False
    evidence = " ".join(part for part in (name or "", packaging_evidence or "") if part).lower()
    return not BOTTLE_PACKAGING.search(evidence) and bool(CAN_PACKAGING.search(evidence))


def clean_url(url: str) -> str:
    return urldefrag(url)[0]


def in_scope(url: str, base: str) -> bool:
    a, b = urlparse(url), urlparse(base)
    return a.scheme in {"http", "https"} and a.netloc.lower() == b.netloc.lower()


def text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def product_records(soup: BeautifulSoup, page_url: str) -> list[dict]:
    found = {}
    # Structured product data is the most reliable source when retailers publish it.
    def walk(obj):
        if isinstance(obj, dict):
            kind = obj.get("@type", [])
            kinds = [kind] if isinstance(kind, str) else kind
            if "Product" in kinds:
                offers = obj.get("offers", [])
                offers = offers if isinstance(offers, list) else [offers]
                price = None
                availability = None
                for offer in offers:
                    if isinstance(offer, dict):
                        price = price or offer.get("price") or offer.get("lowPrice")
                        availability = availability or offer.get("availability")
                url = obj.get("url")
                if isinstance(url, str):
                    url = urljoin(page_url, url)
                    if in_scope(url, page_url):
                        found[clean_url(url)] = {
                            "name": obj.get("name"), "url": clean_url(url),
                            "packaging_evidence": obj.get("description") or "",
                            "price_aed": str(price) if price is not None else None,
                            "availability": availability, "source_page": page_url,
                            "extraction": "jsonld",
                        }
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            walk(json.loads(script.string or script.get_text()))
        except (json.JSONDecodeError, TypeError):
            continue

    # Common commerce themes: WooCommerce, Magento, Shopify and custom product cards.
    selectors = [
        "li.product", ".product-item", ".product-item-info", ".product-card", "[data-product-id]",
        ".product-tile", ".product-grid-item", "article.product",
    ]
    cards = []
    for selector in selectors:
        cards.extend(soup.select(selector))
    for card in cards:
        anchors = card.select('a[href]')
        for anchor in anchors:
            url = clean_url(urljoin(page_url, anchor.get("href", "")))
            if not in_scope(url, page_url) or not PRODUCT_PATH.search(urlparse(url).path):
                continue
            name_node = card.select_one(
                ".woocommerce-loop-product__title, .product-item-link, "
                ".product-title, .product-name, h2, h3"
            )
            name = text(name_node) or text(anchor) or anchor.get("title")
            blob = text(card)
            match = PRICE.search(blob)
            price = match.group(1).replace(",", "") if match else None
            if url not in found:
                found[url] = {
                    "name": name or None, "url": url, "price_aed": price,
                    "packaging_evidence": blob,
                    "availability": None, "source_page": page_url,
                    "extraction": "product_card",
                }

    # Some stores expose product links without semantic card wrappers.
    for anchor in soup.select('a[href]'):
        url = clean_url(urljoin(page_url, anchor.get("href", "")))
        if url in found or not in_scope(url, page_url):
            continue
        if PRODUCT_PATH.search(urlparse(url).path):
            name = text(anchor) or anchor.get("title")
            if name:
                found[url] = {
                    "name": name, "url": url, "price_aed": None, "packaging_evidence": "",
                    "availability": None, "source_page": page_url,
                    "extraction": "product_link",
                }
    # Image-linked product tiles used by custom storefront themes (including category pages
    # that omit conventional .product-card classes).
    for img in soup.select("img[alt]"):
        anchor = img.find_parent("a", href=True)
        if not anchor:
            continue
        url = urljoin(page_url, anchor.get("href", ""))
        if not in_scope(url, page_url) or clean_url(url) == clean_url(page_url):
            continue
        alt = img.get("alt", "").strip()
        if not alt or len(alt) < 5:
            continue
        card = anchor
        for _ in range(4):
            if card.parent and getattr(card.parent, "name", None):
                card = card.parent
                if card.select_one("h2, h3, h4, .price, [class*=price]"):
                    break
        heading = card.select_one("h2, h3, h4, [class*=product-name], [class*=product-title]")
        name = text(heading) or anchor.get("title") or alt
        key = clean_url(url)
        if name and key not in found:
            found[key] = {
                "name": name, "url": key, "price_aed": None, "packaging_evidence": text(card),
                "availability": None, "source_page": page_url,
                "extraction": "image_product_tile",
            }

    return [item for item in found.values() if is_can_product(item.get("name"), item.get("packaging_evidence"))]


def pagination_links(soup: BeautifulSoup, page_url: str) -> list[str]:
    links = []
    for anchor in soup.select('a[href]'):
        href = anchor.get("href", "")
        label = (text(anchor) + " " + anchor.get("rel", [""])[0]).lower()
        classes = " ".join(anchor.get("class", [])).lower()
        rel = anchor.get("rel", [])
        if "next" in rel or "next" in classes or label.strip() in {"next", "›", "»", "2", "3", "4", "5", "6"}:
            target = clean_url(urljoin(page_url, href))
            if in_scope(target, page_url):
                links.append(target)
    return list(dict.fromkeys(links))


def crawl_source(session: requests.Session, retailer: str, start_url: str) -> tuple[list[dict], list[dict]]:
    queue = deque([start_url])
    visited = set()
    products = {}
    pages = []
    while queue and len(visited) < MAX_PAGES_PER_SOURCE:
        url = clean_url(queue.popleft())
        if url in visited:
            continue
        visited.add(url)
        try:
            response = session.get(url, timeout=TIMEOUT)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            if AGE_GATE.search(text(soup)):
                pages.append({
                    "url": response.url, "status": response.status_code,
                    "title": text(soup.title), "products_discovered": 0,
                    "error": "age_gate_interstitial; product data not accessed",
                })
                continue
            page_products = product_records(soup, response.url)
            for item in page_products:
                item["retailer"] = retailer
                products[item["url"]] = item
            pages.append({
                "url": response.url, "status": response.status_code,
                "title": text(soup.title), "products_discovered": len(page_products),
                "error": None,
            })
            for nxt in pagination_links(soup, response.url):
                if nxt not in visited and len(visited) + len(queue) < MAX_PAGES_PER_SOURCE:
                    queue.append(nxt)
        except Exception as exc:
            pages.append({"url": url, "status": None, "title": None,
                          "products_discovered": 0,
                          "error": f"{type(exc).__name__}: {exc}"})
    return list(products.values()), pages



def money_value(raw: str | None) -> float | None:
    if not raw:
        return None
    match = re.search(r"(?<!\d)(\d{1,4}(?:,\d{3})*(?:\.\d{1,2})?)(?!\d)", raw)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
        return value if 0 < value < 100000 else None
    except ValueError:
        return None


def structured_product_data(soup: BeautifulSoup) -> list[dict]:
    found = []
    def walk(obj):
        if isinstance(obj, dict):
            kind = obj.get("@type", [])
            kinds = [kind] if isinstance(kind, str) else kind
            if "Product" in kinds:
                offers = obj.get("offers", [])
                offers = offers if isinstance(offers, list) else [offers]
                for offer in offers:
                    if isinstance(offer, dict):
                        found.append({
                            "name": obj.get("name"),
                            "description": obj.get("description"),
                            "price": offer.get("price") or offer.get("lowPrice"),
                            "currency": offer.get("priceCurrency"),
                            "availability": offer.get("availability"),
                            "brand": (obj.get("brand") or {}).get("name") if isinstance(obj.get("brand"), dict) else obj.get("brand"),
                        })
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            walk(json.loads(script.string or script.get_text()))
        except (json.JSONDecodeError, TypeError):
            continue
    return found


def enrich_product(session: requests.Session, item: dict) -> dict:
    """Read a public product page for a price, stock signal and pack metadata."""
    result = dict(item)
    result.update({
        "page_price_aed": None, "price_status": "not_found",
        "price_source": None, "pack_size": None, "unit_volume_ml": None,
        "availability": item.get("availability"),
    })
    try:
        response = session.get(item["url"], timeout=TIMEOUT)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        if AGE_GATE.search(text(soup)):
            result["availability"] = "age_gate"
            result["price_status"] = "blocked_age_gate"
            result["product_page_status"] = response.status_code
            return result
        title = text(soup.select_one("h1")) or item.get("name")
        if title:
            result["page_name"] = title
        structured = structured_product_data(soup)
        for product in structured:
            if product.get("name") and not is_can_product(product["name"], product.get("description")):
                continue
            value = money_value(str(product.get("price") or ""))
            if value is not None and str(product.get("currency") or "AED").upper() in {"AED", "د.إ", "DHS"}:
                result["page_price_aed"] = value
                result["price_source"] = "jsonld_offer"
                break
            if product.get("availability"):
                result["availability"] = product["availability"]
        if result["page_price_aed"] is None:
            selectors = [
                '[itemprop="price"]', 'meta[property="product:price:amount"]',
                'meta[itemprop="price"]', '[data-price-type="finalPrice"] [data-price-amount]',
                '[data-price-amount]', '.special-price .price', '.product-info-price .price',
                '.summary .price', 'p.price ins .amount', 'p.price .amount',
                '.price ins .woocommerce-Price-amount', '.woocommerce-Price-amount',
            ]
            for selector in selectors:
                node = soup.select_one(selector)
                if not node:
                    continue
                raw = node.get("content") or node.get("data-price-amount") or text(node)
                value = money_value(raw)
                if value is not None:
                    result["page_price_aed"] = value
                    result["price_source"] = f"selector:{selector}"
                    break
        page_text = text(soup)
        stock_text = page_text.lower()
        if any(term in stock_text for term in ("out of stock", "sold out", "currently unavailable", "notify me when in stock", "notify when back in stock")):
            result["availability"] = "out_of_stock"
        elif any(term in stock_text for term in ("in stock", "add to cart", "add to basket", "available for delivery")) and not result.get("availability"):
            result["availability"] = "availability_uncertain"
        if result["page_price_aed"] is not None:
            result["price_status"] = "extracted"
        # Parse pack metadata from the product title, not unrelated page recommendations.
        evidence = " ".join(str(part) for part in (title, item.get("name"), item.get("url")) if part)
        pack = re.search(r"\b(\d{1,2})\s*(?:x|×|pack\s*of)\s*(\d+(?:\.\d+)?)\s*(ml|cl|l)\b", evidence, re.I)
        if pack:
            result["pack_size"] = int(pack.group(1))
            amount = float(pack.group(2))
            unit = pack.group(3).lower()
            result["unit_volume_ml"] = int(amount * (1000 if unit == "l" else 10 if unit == "cl" else 1))
        else:
            count = re.search(r"\b(\d{1,2})\s*(?:cans?|tins?)\b", evidence, re.I) or re.search(r"\b(\d{1,2})\s*[- ]?pack\b", evidence, re.I)
            if count:
                result["pack_size"] = int(count.group(1))
            size = re.search(r"\b(\d+(?:\.\d+)?)\s*(ml|cl|l)\b", evidence, re.I)
            if size:
                amount = float(size.group(1))
                unit = size.group(2).lower()
                result["unit_volume_ml"] = int(amount * (1000 if unit == "l" else 10 if unit == "cl" else 1))
        brand = next((p.get("brand") for p in structured if p.get("brand")), None)
        if brand:
            result["brand"] = brand
            result["brand_source"] = "product_metadata"
        elif evidence:
            cleaned = re.sub(r"^(?:netherlands|singapore|belgium|germany|uae)\s+", "", evidence, flags=re.I)
            first = re.match(r"([A-Za-zÀ-ÿ0-9&'.-]+)", cleaned)
            if first:
                result["brand"] = first.group(1).rstrip(".,")
                result["brand_source"] = "name_guess"
        # An age-confirmation interstitial is not an out-of-stock product page.
        if AGE_GATE.search(page_text):
            result["availability"] = "age_gate"
            result["price_status"] = "blocked_age_gate"
        result["product_page_status"] = response.status_code
    except Exception as exc:
        result["price_status"] = "page_error"
        result["product_page_error"] = f"{type(exc).__name__}: {exc}"
    return result


def main() -> None:
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"})
    catalogue = []
    retailer_reports = []
    for retailer in config.get("retailers", []):
        name = retailer.get("name", "Unknown retailer")
        count_before = len(catalogue)
        page_reports = []
        if retailer.get("age_gate_required"):
            for source in retailer.get("catalogue_urls", []):
                page_reports.append({
                    "url": source, "status": None, "title": None,
                    "products_discovered": 0,
                    "error": "age_gate_required; source not accessed",
                })
            retailer_reports.append({
                "retailer": name, "catalogue_sources": retailer.get("catalogue_urls", []),
                "pages_checked": len(page_reports), "products_discovered": 0,
                "page_results": page_reports,
            })
            print(f"{name}: skipped because retailer requires age confirmation")
            continue
        for source in retailer.get("catalogue_urls", []):
            items, pages = crawl_source(session, name, source)
            catalogue.extend(items)
            page_reports.extend(pages)
        retailer_reports.append({
            "retailer": name,
            "catalogue_sources": retailer.get("catalogue_urls", []),
            "pages_checked": len(page_reports),
            "products_discovered": len({p["url"] for p in catalogue[count_before:]}),
            "page_results": page_reports,
        })
        print(f"{name}: discovered {retailer_reports[-1]['products_discovered']} product links")
    unique = {item["url"]: item for item in catalogue}
    print(f"Reading {len(unique)} public can product pages for price and pack details...")
    enriched = [enrich_product(session, item) for item in unique.values()]
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "destination": config.get("delivery_destination"),
        "retailer_delivery": [
            {
                "retailer": retailer.get("name"),
                "delivery_fee_aed": retailer.get("delivery_fee_aed"),
                "free_delivery_threshold_aed": retailer.get("free_delivery_threshold_aed"),
                "minimum_order_aed": retailer.get("minimum_order_aed"),
                "delivery_policy_notes": retailer.get("delivery_policy_notes"),
            }
            for retailer in config.get("retailers", [])
        ],
        "method": "Public HTML catalogue discovery and public product-page price extraction; cans only (explicit can/tin packaging evidence required)",
        "limitations": [
            "Dynamic/API-rendered listings may not appear in static HTML.",
            "Only listings explicitly identified as cans/tins are included; bottle-labelled and unknown-packaging listings are excluded.",
            "A discovered link is not proof of stock, Al Reem delivery eligibility, or a verified price.",
            "No logins, age gates, bot controls, cart or checkout steps are accessed.",
            "Product-page prices are extraction candidates, not checkout-verified prices; selectors and currency can vary by retailer.",
            "Pack counts and unit volumes are reported only when explicit text is found; missing values are not inferred.",
            "Delivery cost is not calculated here; retailer fees and Al Reem address eligibility require verified rules."
        ],
        "retailer_summary": retailer_reports,
        "price_extraction_summary": {"pages_attempted": len(enriched), "prices_extracted": sum(1 for p in enriched if p.get("page_price_aed") is not None), "pages_with_errors": sum(1 for p in enriched if p.get("price_status") == "page_error")},
        "products": sorted(enriched, key=lambda item: (item["retailer"], (item.get("name") or "").lower())),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {len(unique)} unique product links to {OUT}")


if __name__ == "__main__":
    main()
