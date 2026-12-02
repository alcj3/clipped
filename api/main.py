import json
import math
import re
import time
from collections import deque
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from threading import Lock
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException, Query


CATEGORIES = {
    "Chicken": ["chicken", "turkey"],
    "Beef & pork": ["beef", "pork", "steak", "bacon", "ham", "sausage", "ribs", "lamb", "ground beef"],
    "Fish & seafood": ["seafood", "fish", "salmon", "shrimp", "cod", "crab"],
    "Dairy": ["milk", "cheese", "yogurt", "butter", "cream cheese", "sour cream", "ice cream"],
    "Eggs": ["eggs"],
    "Alcohol": ["beer", "wine", "whiskey", "vodka", "cider", "liquor", "tequila"],
    "Produce": ["apples", "salad", "vegetables", "fruit", "potatoes", "tomatoes", "onions", "oranges", "peppers"],
    "Bread & grains": ["bread", "cereal", "rice", "pasta", "tortillas", "bagels"],
    "Snacks": ["chips", "cookies", "crackers", "chocolate", "popcorn"],
    "Frozen": ["frozen pizza", "frozen vegetables", "frozen meals"],
}

FLIPP_URL = "https://backflipp.wishabi.com/flipp/items/search"
CACHE_SECONDS = 3 * 60 * 60
CACHE_MAX_ENTRIES = 2_000
FLIPP_CALL_LIMIT = 300
FLIPP_WINDOW_SECONDS = 10 * 60
SEARCH_SECONDS = 20
MAX_RESPONSE_BYTES = 5_000_000
_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_inflight: dict[tuple[str, str], Future] = {}
_call_times: deque[float] = deque()
_reserved_calls = 0
_cache_lock = Lock()
_category_order = {category: index for index, category in enumerate(CATEGORIES)}
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def validate_search(zipcode: str, categories: str) -> tuple[str, list[str]]:
    if not re.fullmatch(r"[0-9]{5}", zipcode):
        raise ValueError("Zip code must be exactly 5 digits.")

    requested = [name.strip() for name in categories.split(",") if name.strip()]
    if not requested:
        raise ValueError("Choose at least one category.")
    unknown = [name for name in requested if name not in CATEGORIES]
    if unknown:
        raise ValueError(f"Unknown categories: {', '.join(unknown)}.")

    return zipcode, list(dict.fromkeys(requested))


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _timestamp(value: object) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _number(value: object) -> int | float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return value if math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


def _price_text(item: dict, price: int | float | None) -> str | None:
    try:
        prefix = _text(item.get("pre_price_text"))
        amount = f"{price:.2f}" if price is not None else ""
        if price is not None:
            if prefix.endswith("$"):
                amount = f"{prefix}{amount}"
            elif prefix.endswith("/"):
                amount = f"{prefix}${amount}"
            elif prefix:
                amount = f"{prefix} ${amount}"
            else:
                amount = f"${amount}"
        elif prefix:
            amount = prefix
        parts = [amount, _text(item.get("post_price_text")), _text(item.get("sale_story"))[:200]]
        return " ".join(part for part in parts if part)
    except (TypeError, ValueError, OverflowError):
        return None


def build_stores(search_results: list[tuple[str, list[dict]]], now: datetime) -> dict:
    """Filter and group raw Flipp items without performing any I/O."""
    seen_ids = set()
    seen_deals = set()
    grouped: dict[str, list[dict]] = {}

    for category, items in search_results:
        for item in items:
            if not isinstance(item, dict) or not _text(item.get("_L1")).startswith("Food"):
                continue

            valid_from = _timestamp(item.get("valid_from"))
            valid_to = _timestamp(item.get("valid_to"))
            if valid_from is None or valid_to is None or not valid_from <= now <= valid_to:
                continue

            item_id = item.get("id")
            store = _text(item.get("merchant_name"))[:200]
            name = _text(item.get("name"))[:200]
            if not isinstance(item_id, (str, int)) or isinstance(item_id, bool) or not store or not name:
                continue

            raw_price = item.get("current_price")
            price = _number(raw_price)
            if raw_price is not None and price is None:
                continue
            if price is not None and price < 0:
                continue
            raw_original_price = item.get("original_price")
            original_price = _number(raw_original_price)
            if raw_original_price is not None and original_price is None:
                continue

            identity = (store, name, price)
            if item_id in seen_ids or identity in seen_deals:
                continue
            price_text = _price_text(item, price)
            image = _text(item.get("clean_image_url"))
            if price_text is None or (price is None and not price_text):
                continue

            seen_ids.add(item_id)
            seen_deals.add(identity)
            grouped.setdefault(store, []).append({
                "id": item_id,
                "category": category,
                "name": name,
                "price": price,
                "price_text": price_text,
                "original_price": original_price,
                "valid_to": valid_to.isoformat(),
                "image": image if image.startswith("https://") else "",
                "sale_story": _text(item.get("sale_story"))[:200],
            })

    stores = []
    for name, deals in grouped.items():
        deals.sort(key=lambda deal: (_category_order.get(deal["category"], len(CATEGORIES)), deal["name"].casefold()))
        stores.append({"name": name, "count": len(deals), "deals": deals})
    stores.sort(key=lambda store: (-store["count"], store["name"].casefold()))
    return {"stores": stores}


def _drop_expired(now: float) -> None:
    for key, (cached_at, _) in list(_cache.items()):
        if now - cached_at >= CACHE_SECONDS:
            del _cache[key]
    while _call_times and now - _call_times[0] >= FLIPP_WINDOW_SECONDS:
        _call_times.popleft()


def _store_cache(key: tuple[str, str], items: list[dict]) -> None:
    now = time.monotonic()
    with _cache_lock:
        _drop_expired(now)
        _cache.pop(key, None)
        _cache[key] = (now, items)
        while len(_cache) > CACHE_MAX_ENTRIES:
            _cache.pop(next(iter(_cache)))


def _request_keyword(zipcode: str, keyword: str) -> list[dict]:
    query = urlencode({"locale": "en-us", "postal_code": zipcode, "q": keyword})
    request = Request(
        f"{FLIPP_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": "clipped/1.0 (personal flyer search)"},
    )
    with urlopen(request, timeout=10) as response:
        payload = response.read(MAX_RESPONSE_BYTES + 1)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("Flipp response was too large")
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("Flipp response did not contain items")
    return data["items"]


def _plan_fetches(zipcode: str, keywords: list[str]) -> tuple[dict[str, Future], list[str]]:
    global _reserved_calls

    fetches = {}
    leaders = []
    missing = []
    now = time.monotonic()
    with _cache_lock:
        _drop_expired(now)
        for keyword in dict.fromkeys(keywords):
            key = (zipcode, keyword)
            cached = _cache.get(key)
            if cached:
                future = Future()
                future.set_result(cached[1])
                fetches[keyword] = future
            elif key in _inflight:
                fetches[keyword] = _inflight[key]
            else:
                missing.append(keyword)

        if len(_call_times) + _reserved_calls + len(missing) > FLIPP_CALL_LIMIT:
            raise HTTPException(status_code=429, detail="Too many searches right now. Try again in a few minutes.")

        for keyword in missing:
            future = Future()
            _inflight[(zipcode, keyword)] = future
            fetches[keyword] = future
            leaders.append(keyword)
        _reserved_calls += len(missing)
    return fetches, leaders


def _fetch_and_cache(zipcode: str, keyword: str, future: Future) -> None:
    global _reserved_calls

    key = (zipcode, keyword)
    with _cache_lock:
        _reserved_calls -= 1
        _call_times.append(time.monotonic())
    try:
        items = _request_keyword(zipcode, keyword)
    except Exception as error:
        with _cache_lock:
            future.set_exception(error)
            if _inflight.get(key) is future:
                del _inflight[key]
    else:
        _store_cache(key, items)
        with _cache_lock:
            future.set_result(items)
            if _inflight.get(key) is future:
                del _inflight[key]


def _cancel_fetch(zipcode: str, keyword: str, future: Future) -> None:
    global _reserved_calls

    with _cache_lock:
        _reserved_calls -= 1
        if _inflight.get((zipcode, keyword)) is future:
            del _inflight[(zipcode, keyword)]
        future.set_exception(TimeoutError("Flipp call cancelled"))


def fetch_keyword(zipcode: str, keyword: str) -> list[dict]:
    fetches, leaders = _plan_fetches(zipcode, [keyword])
    if keyword in leaders:
        _fetch_and_cache(zipcode, keyword, fetches[keyword])
    return fetches[keyword].result()


@app.get("/api/deals")
def get_deals(zipcode: str = Query(default="", alias="zip"), categories: str = Query(default="")) -> dict:
    try:
        zipcode, selected = validate_search(zipcode, categories)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    searches = [(category, keyword) for category in selected for keyword in CATEGORIES[category]]
    keywords = list(dict.fromkeys(keyword for _, keyword in searches))
    fetches, leaders = _plan_fetches(zipcode, keywords)
    executor = ThreadPoolExecutor(max_workers=4)
    tasks = {}
    try:
        for keyword in leaders:
            tasks[keyword] = executor.submit(_fetch_and_cache, zipcode, keyword, fetches[keyword])

        deadline = time.monotonic() + SEARCH_SECONDS
        pending = {fetches[keyword]: keyword for keyword in keywords}
        fetched_items = {}
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Flipp search deadline exceeded")
            done, _ = wait(set(pending), timeout=remaining, return_when=FIRST_EXCEPTION)
            if not done:
                raise TimeoutError("Flipp search deadline exceeded")
            for future in done:
                fetched_items[pending.pop(future)] = future.result()
        results = [(category, fetched_items[keyword]) for category, keyword in searches]
    except (URLError, TimeoutError, OSError, ValueError, TypeError) as error:
        raise HTTPException(status_code=502, detail="flyer source unavailable") from error
    finally:
        for keyword, task in tasks.items():
            if task.cancel():
                _cancel_fetch(zipcode, keyword, fetches[keyword])
        executor.shutdown(wait=False, cancel_futures=True)

    return build_stores(results, datetime.now(timezone.utc))
