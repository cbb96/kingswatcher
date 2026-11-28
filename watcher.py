from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

AWST = datetime.timezone(datetime.timedelta(hours=8))
WATCHLIST_FILE = Path("watchlist.json")
OUTPUT_FILE = Path("docs/prices.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-AU,en;q=0.9",
}


def canonical_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme or 'https'}://{parsed.netloc}{path}"


def extract_url_key(url: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return ""
    last = path.split("/")[-1]
    return re.sub(r"\.html?$", "", last, flags=re.I)


def parse_price(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)):
        return round(float(val), 2) if val > 0 else None
    if not val:
        return None
    cleaned = str(val).replace(",", "")
    m = re.search(r"(\d+(?:\.\d{1,2})?)", cleaned)
    if not m:
        return None
    num = round(float(m.group(1)), 2)
    return num if num > 0 else None


def load_watchlist() -> List[Dict[str, Any]]:
    if not WATCHLIST_FILE.exists():
        return []
    raw = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
    items: List[Dict[str, Any]] = []

    # Supports both list format and Tampermonkey export dict format
    if isinstance(raw, dict):
        for url, info in raw.items():
            items.append({
                "url": canonical_url(info.get("url") or url),
                "target_price": parse_price(info.get("targetPrice") or info.get("target_price")),
                "name": info.get("name", ""),
                "sku": info.get("sku", ""),
            })
    elif isinstance(raw, list):
        for info in raw:
            if isinstance(info, str):
                items.append({"url": canonical_url(info), "target_price": None, "name": "", "sku": ""})
            elif isinstance(info, dict) and info.get("url"):
                items.append({
                    "url": canonical_url(info["url"]),
                    "target_price": parse_price(info.get("target_price") or info.get("targetPrice")),
                    "name": info.get("name", ""),
                    "sku": info.get("sku", ""),
                })
    return items


def load_existing_prices() -> Dict[str, Any]:
    if not OUTPUT_FILE.exists():
        return {"updated_at": "", "items": []}
    try:
        return json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"updated_at": "", "items": []}


def fetch_via_graphql(url: str, sku: str = "") -> Optional[Dict[str, Any]]:
    url_key = extract_url_key(url)
    filter_field = "sku" if sku else "url_key"
    val = sku or url_key
    if not val:
        return None

    query = f"""
    query($val: String!) {{
      products(filter: {{ {filter_field}: {{ eq: $val }} }}) {{
        items {{
          name
          sku
          stock_status
          small_image {{ url }}
          price_range {{
            minimum_price {{
              regular_price {{ value }}
              final_price {{ value }}
            }}
          }}
        }}
      }}
    }}
    """
    try:
        resp = requests.post(
            "https://www.4wdsupacentre.com.au/graphql",
            json={"query": query, "variables": {"val": val}},
            headers={**HEADERS, "Content-Type": "application/json", "Accept": "application/json"},
            timeout=18,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        items = (data.get("data") or {}).get("products", {}).get("items") or []
        if not items:
            return None
        item = items[0]
        min_price = (item.get("price_range") or {}).get("minimum_price") or {}
        final_p = (min_price.get("final_price") or {}).get("value")
        reg_p = (min_price.get("regular_price") or {}).get("value")
        price = parse_price(final_p if final_p is not None else reg_p)
        if not price:
            return None
        return {
            "name": item.get("name") or "",
            "sku": item.get("sku") or sku,
            "price": price,
            "image": (item.get("small_image") or {}).get("url") or "",
            "in_stock": item.get("stock_status") == "IN_STOCK" if item.get("stock_status") else None,
        }
    except Exception:
        return None


def parse_html_product(html: str) -> Optional[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")

    # 1. JSON-LD Product Schema
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            payload = json.loads(script.string or "")
        except Exception:
            continue
        stack = list(payload) if isinstance(payload, list) else [payload]
        while stack:
            node = stack.pop(0)
            if not isinstance(node, dict):
                continue
            if isinstance(node.get("@graph"), list):
                stack.extend(node["@graph"])
            t = node.get("@type")
            if t == "Product" or (isinstance(t, list) and "Product" in t):
                offers = node.get("offers")
                if isinstance(offers, list) and offers:
                    offers = offers[0]
                if isinstance(offers, dict):
                    price = parse_price(offers.get("price") or offers.get("lowPrice"))
                    if price:
                        img = node.get("image")
                        if isinstance(img, list) and img:
                            img = img[0]
                        avail = str(offers.get("availability") or "")
                        return {
                            "name": str(node.get("name") or "").strip(),
                            "sku": str(node.get("sku") or "").strip(),
                            "price": price,
                            "image": str(img or ""),
                            "in_stock": ("outofstock" not in avail.lower()) if avail else None,
                        }

    # 2. Meta tags / explicit "199.16AUD" token
    title_el = soup.select_one("main h1, h1")
    og_title = soup.select_one('meta[property="og:title"]')
    og_img = soup.select_one('meta[property="og:image"]')
    name = (
        (title_el.get_text(" ", strip=True) if title_el else "")
        or (og_title.get("content", "").strip() if og_title else "")
    )
    image = og_img.get("content", "").strip() if og_img else ""

    price = None
    for sel in ('meta[property="product:price:amount"]', '[itemprop="price"]'):
        el = soup.select_one(sel)
        if el:
            price = parse_price(el.get("content") or el.get_text(strip=True))
            if price:
                break

    text = soup.get_text(" ", strip=True)
    if not price:
        m = re.search(r"(\d[\d,]*\.\d{2})\s*AUD\b", text)
        if m:
            price = parse_price(m.group(1))

    if not price:
        return None

    sku = ""
    sku_m = re.search(r"(?:Show Barcode|SKU)\s*[:\s]+([A-Z0-9][A-Z0-9\-_]{3,})", text, re.I)
    if sku_m:
        sku = sku_m.group(1).strip()

    in_stock = None
    if re.search(r"\bIN STOCK\b", text, re.I):
        in_stock = True
    elif re.search(r"\bOUT OF STOCK\b", text, re.I):
        in_stock = False

    return {"name": name, "sku": sku, "price": price, "image": image, "in_stock": in_stock}


def fetch_via_http(url: str) -> Optional[Dict[str, Any]]:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        if resp.status_code >= 400:
            return None
        return parse_html_product(resp.text)
    except Exception:
        return None


def fetch_via_playwright(url: str) -> Optional[Dict[str, Any]]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            ctx = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                locale="en-AU",
                timezone_id="Australia/Perth",
                viewport={"width": 1280, "height": 900},
            )
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            # Wait for React/PWA Studio price or H1 to hydrate
            for _ in range(12):
                html = page.content()
                parsed = parse_html_product(html)
                if parsed and parsed.get("price"):
                    browser.close()
                    return parsed
                page.wait_for_timeout(1000)
            browser.close()
    except Exception as exc:
        print(f"  [Playwright fallback error] {exc}")
    return None


def fetch_product(url: str, sku: str = "") -> Optional[Dict[str, Any]]:
    for fn_name, fn in [
        ("GraphQL", lambda: fetch_via_graphql(url, sku)),
        ("HTTP", lambda: fetch_via_http(url)),
        ("Playwright", lambda: fetch_via_playwright(url)),
    ]:
        data = fn()
        if data and data.get("price"):
            print(f"  -> fetched via {fn_name}: ${data['price']:.2f}")
            return data
    return None


def send_notifications(alerts: List[str]) -> None:
    if not alerts:
        return
    message = "\n".join(alerts)

    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        try:
            requests.post(discord_url, json={"content": f"**4WD Supacentre Price Alerts**\n{message}"}, timeout=10)
        except Exception as exc:
            print(f"Discord notification failed: {exc}")

    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if ntfy_topic:
        try:
            requests.post(
                f"https://ntfy.sh/{ntfy_topic}",
                data=message.encode("utf-8"),
                headers={"Title": "4WD Supacentre Price Alert", "Tags": "moneybag"},
                timeout=10,
            )
        except Exception as exc:
            print(f"ntfy notification failed: {exc}")


def run_check() -> None:
    watchlist = load_watchlist()
    if not watchlist:
        print("watchlist.json is empty.")
        return

    existing_doc = load_existing_prices()
    existing_by_url = {canonical_url(x["url"]): x for x in existing_doc.get("items", []) if x.get("url")}

    now = datetime.datetime.now(AWST)
    today_str = now.strftime("%Y-%m-%d")
    now_iso = now.strftime("%Y-%m-%d %I:%M %p AWST")

    updated_items: List[Dict[str, Any]] = []
    alerts: List[str] = []

    for idx, watch in enumerate(watchlist):
        url = canonical_url(watch["url"])
        prev = existing_by_url.get(url, {})
        print(f"[{idx + 1}/{len(watchlist)}] Checking {url}")

        fresh = fetch_product(url, watch.get("sku") or prev.get("sku", ""))
        target = watch.get("target_price")

        if not fresh:
            print("  -> FAILED to extract price (keeping previous data)")
            if prev:
                prev["status"] = "error"
                prev["target_price"] = target
                updated_items.append(prev)
            else:
                updated_items.append({
                    "url": url,
                    "name": watch.get("name") or extract_url_key(url).replace("-", " ").title(),
                    "sku": "",
                    "image": "",
                    "target_price": target,
                    "current_price": None,
                    "previous_price": None,
                    "initial_price": None,
                    "lowest_price": None,
                    "highest_price": None,
                    "in_stock": None,
                    "last_checked": now_iso,
                    "status": "error",
                    "history": [],
                })
            continue

        price = fresh["price"]
        name = watch.get("name") or fresh.get("name") or prev.get("name") or url
        prev_price = prev.get("current_price")
        initial_price = prev.get("initial_price") or price
        lowest = min(prev.get("lowest_price") or price, price)
        highest = max(prev.get("highest_price") or price, price)

        history: List[Dict[str, Any]] = list(prev.get("history") or [])
        if history and history[-1].get("date") == today_str:
            history[-1]["price"] = price
        else:
            history.append({"date": today_str, "price": price})
        history = history[-180:]  # Keep up to ~6 months daily

        status = "unchanged"
        if target and price <= target:
            status = "target_hit"
            if prev_price is None or prev_price > target or price < prev_price:
                alerts.append(f"🎯 TARGET HIT: {name} is ${price:.2f} (Target: ${target:.2f})\n{url}")
        elif prev_price is not None and price < prev_price:
            status = "dropped"
            alerts.append(f"📉 PRICE DROP: {name}: ${prev_price:.2f} → ${price:.2f}\n{url}")
        elif prev_price is not None and price > prev_price:
            status = "rose"

        updated_items.append({
            "url": url,
            "name": name,
            "sku": fresh.get("sku") or prev.get("sku", ""),
            "image": fresh.get("image") or prev.get("image", ""),
            "target_price": target,
            "current_price": price,
            "previous_price": prev_price,
            "initial_price": initial_price,
            "lowest_price": lowest,
            "highest_price": highest,
            "in_stock": fresh.get("in_stock"),
            "last_checked": now_iso,
            "status": status,
            "history": history,
        })

        time.sleep(0.5)

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(
        json.dumps({"updated_at": now_iso, "items": updated_items}, indent=2),
        encoding="utf-8",
    )
    print(f"Saved {len(updated_items)} items to {OUTPUT_FILE}")
    send_notifications(alerts)


def add_product_cli(url: str, target: Optional[float], name: str) -> None:
    items = load_watchlist()
    c_url = canonical_url(url)
    items = [x for x in items if canonical_url(x["url"]) != c_url]
    items.append({"url": c_url, "target_price": target, "name": name})
    WATCHLIST_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")
    print(f"Added {c_url} (target={target}) to {WATCHLIST_FILE}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="4WD Supacentre Daily Price Watcher")
    parser.add_argument("--add", help="Add a product URL to watchlist.json")
    parser.add_argument("--target", type=float, default=None, help="Target price in AUD")
    parser.add_argument("--name", default="", help="Optional display name")
    args = parser.parse_args()

    if args.add:
        add_product_cli(args.add, args.target, args.name)
    else:
        run_check()
