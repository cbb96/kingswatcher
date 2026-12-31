"""Kingswatcher: snapshots every product on 4wdsupacentre.com.au.

Reads the store's public product feed, records price changes for everything it
sells, and writes small JSON files that docs/index.html searches in the browser.
Standard library only, so there is nothing to install.

  docs/catalog.json      every product, one row per line
  docs/history/NN.json   price changes, split into 64 files
  docs/watch.json        watchlist.json matched to products
  docs/status.json       when the last check finished
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

STORE = "https://www.4wdsupacentre.com.au"
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
AWST = timezone(timedelta(hours=8))
SHARDS = 64
PAGE_SIZE = 250
MAX_PAGES = 100          # the store refuses anything past 25,000 products
MAX_POINTS = 400         # price changes kept per product
FORGET_AFTER = 400       # checks a product can be missing before it is dropped
COLUMNS = ["handle", "title", "sku", "price", "prev", "low", "high",
           "changed", "image", "in_stock", "bundle", "missing", "since"]
UA = "Mozilla/5.0 (X11; Linux x64) kingswatcher/2.0 (+https://github.com/cbb96/kingswatcher)"


def fetch_page(page: int) -> list[dict]:
    url = f"{STORE}/products.json?limit={PAGE_SIZE}&page={page}"
    error = None
    for attempt in range(5):
        wait = 5 * 2 ** attempt
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.load(resp)["products"]
        except urllib.error.HTTPError as exc:
            error = exc
            if exc.code not in (403, 408, 429, 430) and exc.code < 500:
                break
            retry = exc.headers.get("Retry-After", "")
            if retry.isdigit():
                wait = min(int(retry), 120)
        except (OSError, ValueError, KeyError) as exc:
            error = exc
        print(f"  page {page}: {error}; retrying in {wait}s")
        time.sleep(wait)
    raise RuntimeError(f"could not read page {page} of the product feed: {error}")


def simplify(product: dict) -> dict | None:
    variants = [v for v in product.get("variants", []) if float(v.get("price") or 0) > 0]
    if not variants:
        return None
    buyable = [v for v in variants if v.get("available")]
    best = min(buyable or variants, key=lambda v: float(v["price"]))
    images = product.get("images") or []
    return {
        "handle": product["handle"],
        "title": " ".join(product["title"].split()),
        "sku": best.get("sku") or "",
        "price": round(float(best["price"]), 2),
        "image": images[0]["src"].split("?")[0] if images else "",
        "in_stock": int(bool(buyable)),
        "bundle": int(product.get("product_type") == "bundle"),
    }


def crawl() -> dict[str, dict]:
    found: dict[str, dict] = {}
    for page in range(1, MAX_PAGES + 1):
        products = fetch_page(page)
        if not products:
            break
        for product in products:
            item = simplify(product)
            if item:
                found[item["handle"]] = item
        print(f"  page {page}: {len(found)} products so far")
        time.sleep(1)
    return found


def shard_of(handle: str) -> int:
    """Must match shardOf() in docs/index.html."""
    return sum(ord(c) for c in handle) % SHARDS


def read_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def load_catalog() -> dict[str, dict]:
    rows = read_json(DOCS / "catalog.json", {"items": []})["items"]
    return {row[0]: dict(zip(COLUMNS, row)) for row in rows}


def save_catalog(catalog: dict[str, dict]) -> None:
    rows = ",\n".join(dump([catalog[h][c] for c in COLUMNS]) for h in sorted(catalog))
    (DOCS / "catalog.json").write_text('{"items":[\n' + rows + "\n]}\n", encoding="utf-8")


def load_history() -> dict[str, list]:
    history: dict[str, list] = {}
    for path in (DOCS / "history").glob("*.json"):
        history.update(read_json(path, {}))
    return history


def save_history(history: dict[str, list]) -> None:
    folder = DOCS / "history"
    folder.mkdir(parents=True, exist_ok=True)
    shards: list[list[str]] = [[] for _ in range(SHARDS)]
    for handle in sorted(history):
        shards[shard_of(handle)].append(f"{dump(handle)}:{dump(history[handle])}")
    for n, lines in enumerate(shards):
        (folder / f"{n:02d}.json").write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


def import_old_history(found: dict[str, dict]) -> dict[str, list]:
    """First run only: carry over the daily prices the previous version recorded."""
    by_sku = {item["sku"]: handle for handle, item in found.items() if item["sku"]}
    imported: dict[str, list] = {}
    for old in read_json(DOCS / "prices.json", {"items": []})["items"]:
        handle = by_sku.get(old.get("sku")) or url_handle(old["url"])
        if handle not in found:
            continue
        points: list = []
        for entry in old.get("history", []):
            when = datetime.strptime(entry["date"], "%Y-%m-%d").replace(hour=12, tzinfo=AWST)
            if not points or points[-1][1] != entry["price"]:
                points.append([int(when.timestamp()), entry["price"]])
        if points:
            imported[handle] = points
    return imported


def update(catalog: dict[str, dict], history: dict[str, list], found: dict[str, dict], now: int) -> None:
    """Merge a finished crawl into catalog and history, in place."""
    for handle, item in found.items():
        points = history.setdefault(handle, [])
        if not points or points[-1][1] != item["price"]:
            points.append([now, item["price"]])
            del points[:-MAX_POINTS]
        prices = [p[1] for p in points]
        old = catalog.get(handle, {})
        catalog[handle] = {
            **item,
            "prev": prices[-2] if len(prices) > 1 else None,
            "low": min(prices + [old.get("low", prices[0])]),
            "high": max(prices + [old.get("high", prices[0])]),
            "changed": points[-1][0],
            "missing": 0,
            "since": old.get("since", points[0][0]),
        }
    for handle in [h for h in catalog if h not in found]:
        catalog[handle]["missing"] += 1
        if catalog[handle]["missing"] > FORGET_AFTER:
            del catalog[handle]
            history.pop(handle, None)


def url_handle(url: str) -> str:
    last = urlparse(url.strip()).path.rstrip("/").split("/")[-1]
    return re.sub(r"\.html?$", "", last, flags=re.I)


def load_watches(catalog: dict[str, dict]) -> list[dict]:
    """Match watchlist.json to products. Old .html links are matched by SKU too."""
    by_sku = {item["sku"]: handle for handle, item in catalog.items() if item["sku"]}
    old_skus = {url_handle(i["url"]): i.get("sku")
                for i in read_json(DOCS / "prices.json", {"items": []})["items"]}
    watches = []
    for entry in read_json(ROOT / "watchlist.json", []):
        entry = {"url": entry} if isinstance(entry, str) else entry
        handle = url_handle(entry["url"])
        if handle not in catalog:
            handle = by_sku.get(entry.get("sku") or old_skus.get(handle), handle)
        if handle in catalog:
            target = entry.get("target_price")
            watches.append({"handle": handle, "target": float(target) if target else None})
        else:
            print(f"  watchlist: no product found for {entry['url']}")
    return watches


def find_alerts(watches: list[dict], before: dict[str, float], catalog: dict[str, dict]) -> list[str]:
    alerts = []
    for watch in watches:
        item = catalog[watch["handle"]]
        old, new, target = before.get(watch["handle"]), item["price"], watch["target"]
        if item["missing"] or old is None or new >= old:
            continue
        link = f"{STORE}/products/{item['handle']}"
        if target and new <= target:
            alerts.append(f"Target hit: {item['title']} is ${new:.2f} (target ${target:.2f})\n{link}")
        elif not target:
            alerts.append(f"Price drop: {item['title']} ${old:.2f} to ${new:.2f}\n{link}")
    return alerts


def post(url: str, body: bytes, headers: dict[str, str]) -> None:
    try:
        req = urllib.request.Request(url, data=body, headers={"User-Agent": UA, **headers})
        urllib.request.urlopen(req, timeout=15).close()
    except OSError as exc:
        print(f"  alert failed: {type(exc).__name__}")   # never print the secret URL


def send_alerts(alerts: list[str]) -> None:
    discord = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    ntfy = os.environ.get("NTFY_TOPIC", "").strip()
    for alert in alerts:
        print(alert)
        if discord:
            post(discord, json.dumps({"content": alert}).encode(), {"Content-Type": "application/json"})
        if ntfy:
            post(f"https://ntfy.sh/{ntfy}", alert.encode(), {"Title": "Kingswatcher", "Tags": "moneybag"})


def main() -> None:
    print("Reading the store's product feed")
    found = crawl()
    catalog = load_catalog()
    listed = sum(1 for item in catalog.values() if not item["missing"])
    if not found or len(found) < listed * 0.6:
        sys.exit(f"Only {len(found)} products came back, expected about {listed}. Nothing was changed.")

    history = load_history() if catalog else import_old_history(found)
    before = {handle: item["price"] for handle, item in catalog.items()}
    now = int(time.time())
    update(catalog, history, found, now)
    watches = load_watches(catalog)

    save_catalog(catalog)
    save_history(history)
    (DOCS / "watch.json").write_text(dump(watches) + "\n", encoding="utf-8")
    changed = sum(1 for h, i in found.items() if h in before and before[h] != i["price"])
    (DOCS / "status.json").write_text(
        dump({"updated": now, "products": len(found), "changed": changed}) + "\n", encoding="utf-8")
    print(f"Saved {len(found)} products, {changed} price changes")
    send_alerts(find_alerts(watches, before, catalog))


if __name__ == "__main__":
    main()
