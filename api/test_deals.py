import asyncio
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier, Event
from unittest.mock import patch

from fastapi import HTTPException

import main
from main import build_stores, get_deals, validate_search


NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)


def item(item_id, merchant, name, price, **changes):
    raw = {
        "id": item_id,
        "merchant_name": merchant,
        "name": name,
        "current_price": price,
        "original_price": None,
        "pre_price_text": None,
        "post_price_text": "lb",
        "sale_story": None,
        "valid_from": "2026-11-11T00:00:00+00:00",
        "valid_to": "2026-11-18T00:00:00+00:00",
        "clean_image_url": "https://example.com/deal.jpg",
        "_L1": "Food, Beverages & Tobacco",
    }
    raw.update(changes)
    return raw


async def request_status(path):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await main.app({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("test", 123),
        "server": ("test", 80),
        "root_path": "",
    }, receive, send)
    return next(message["status"] for message in messages if message["type"] == "http.response.start")


class BuildStoresTest(unittest.TestCase):
    def test_filters_food_and_current_flyers_then_dedupes_and_sorts(self):
        results = [
            ("Chicken", [
                item(1, "Alpha Market", "Chicken thighs", 2.99),
                item(2, "Beta Market", "Chicken breast", 3.99),
                item(3, "Pet Store", "Chicken dog food", 8.99, _L1="Animals & Pet Supplies"),
                item(4, "Old Store", "Expired chicken", 1.99, valid_to="2026-11-15T00:00:00+00:00"),
                item(5, "Future Store", "Future chicken", 1.99, valid_from="2026-11-17T00:00:00+00:00"),
            ]),
            ("Dairy", [
                item(1, "Alpha Market", "Duplicate id", 2.99),
                item(6, "Beta Market", "Chicken breast", 3.99),
                item(7, "Beta Market", "Milk", 4.50, pre_price_text="2/", post_price_text="ea", original_price=5.00),
            ]),
        ]

        stores = build_stores(results, NOW)["stores"]

        self.assertEqual([store["name"] for store in stores], ["Beta Market", "Alpha Market"])
        self.assertEqual([store["count"] for store in stores], [2, 1])
        self.assertEqual({deal["id"] for store in stores for deal in store["deals"]}, {1, 2, 7})
        self.assertEqual(stores[1]["deals"][0]["category"], "Chicken")
        self.assertEqual(stores[0]["deals"][1]["price_text"], "2/$4.50 ea")
        self.assertEqual(stores[0]["deals"][1]["original_price"], 5.00)

    def test_only_keeps_bounded_https_flyer_images(self):
        results = [("Chicken", [
            item(1, "Alpha Market", "HTTP image", 2.99, clean_image_url="http://example.com/deal.jpg"),
            item(2, "Alpha Market", "Missing image", 2.99, clean_image_url=None),
            item(3, "Alpha Market", "Secure image", 2.99),
            item(4, "Alpha Market", "Long image", 2.99,
                 clean_image_url="https://example.com/" + "x" * 2_000),
        ])]

        deals = build_stores(results, NOW)["stores"][0]["deals"]
        by_name = {deal["name"]: deal for deal in deals}

        self.assertEqual(by_name["HTTP image"]["image"], "")
        self.assertEqual(by_name["Missing image"]["image"], "")
        self.assertEqual(by_name["Secure image"]["image"], "https://example.com/deal.jpg")
        self.assertEqual(by_name["Long image"]["image"], "")

    def test_strips_and_caps_sale_story(self):
        results = [("Chicken", [
            item(1, "Alpha Market", "Long story", 2.99, sale_story="  LIMIT 4 " + "x" * 220 + "  "),
            item(2, "Alpha Market", "Missing story", 2.99),
        ])]

        deals = build_stores(results, NOW)["stores"][0]["deals"]
        by_name = {deal["name"]: deal for deal in deals}

        self.assertEqual(by_name["Long story"]["sale_story"], "LIMIT 4 " + "x" * 192)
        self.assertEqual(len(by_name["Long story"]["sale_story"]), 200)
        self.assertEqual(by_name["Missing story"]["sale_story"], "")

    def test_overflowing_date_and_price_drop_only_those_items(self):
        results = [("Chicken", [
            item(1, "Alpha Market", "Bad date", 2.99, valid_from="0001-01-01T00:00:00+05:00"),
            item(2, "Alpha Market", "Good chicken", 2.99),
            item(3, "Alpha Market", "Bad price", 10**400),
        ])]

        deals = build_stores(results, NOW)["stores"][0]["deals"]

        self.assertEqual([deal["id"] for deal in deals], [2])

    def test_week_date_is_returned_as_iso_datetime_with_offset(self):
        results = [("Chicken", [item(1, "Alpha Market", "Chicken", 2.99, valid_to="2026-W52-7")])]

        deal = build_stores(results, NOW)["stores"][0]["deals"][0]

        self.assertEqual(deal["valid_to"], "2026-12-27T00:00:00+00:00")

    def test_negative_price_is_dropped(self):
        results = [("Chicken", [
            item(1, "Alpha Market", "Negative price", -5),
            item(2, "Alpha Market", "Good price", 2.99),
        ])]

        deals = build_stores(results, NOW)["stores"][0]["deals"]

        self.assertEqual([deal["id"] for deal in deals], [2])

    def test_dollar_prefix_is_not_duplicated(self):
        results = [("Chicken", [item(1, "Alpha Market", "Chicken", 2.99, pre_price_text="$", post_price_text="")])]

        deal = build_stores(results, NOW)["stores"][0]["deals"][0]

        self.assertEqual(deal["price_text"], "$2.99")

    def test_long_name_store_and_story_are_capped(self):
        story = "LIMIT 4 " + "x" * 500
        results = [("Chicken", [item(1, "S" * 250, "N" * 300, 2.99, sale_story=story)])]

        store = build_stores(results, NOW)["stores"][0]
        deal = store["deals"][0]

        self.assertEqual(store["name"], "S" * 200)
        self.assertEqual(deal["name"], "N" * 200)
        self.assertEqual(deal["sale_story"], story[:200])
        self.assertEqual(len(deal["sale_story"]), 200)
        self.assertTrue(deal["price_text"].endswith(story[:200]))

    def test_price_text_parts_and_assembled_text_are_capped(self):
        results = [("Chicken", [
            item(1, "Alpha Market", "Long price parts", 2.99,
                 pre_price_text="P" * 50, post_price_text="Q" * 50),
            item(2, "Alpha Market", "Long assembled price", 1e300,
                 pre_price_text="P" * 50, post_price_text="Q" * 50, sale_story="S" * 250),
        ])]

        deals = build_stores(results, NOW)["stores"][0]["deals"]
        by_name = {deal["name"]: deal for deal in deals}

        self.assertEqual(by_name["Long price parts"]["price_text"], "P" * 40 + " $2.99 " + "Q" * 40)
        self.assertEqual(len(by_name["Long assembled price"]["price_text"]), 300)

    def test_oversized_ids_are_dropped(self):
        results = [("Chicken", [
            item("x" * 101, "Alpha Market", "Long string id", 2.99),
            item(10**18, "Alpha Market", "Long integer id", 2.99),
            item("x" * 100, "Alpha Market", "Maximum string id", 2.99),
            item(10**18 - 1, "Alpha Market", "Maximum integer id", 2.99),
        ])]

        deals = build_stores(results, NOW)["stores"][0]["deals"]

        self.assertEqual({deal["name"] for deal in deals}, {"Maximum string id", "Maximum integer id"})

    def test_original_price_must_be_finite_and_above_current_price(self):
        for original_price in (-3, float("inf"), float("-inf"), float("nan"), 2.99, 2.00):
            with self.subTest(original_price=original_price):
                results = [("Chicken", [
                    item(1, "Alpha Market", "Chicken", 2.99, original_price=original_price),
                ])]

                deal = build_stores(results, NOW)["stores"][0]["deals"][0]

                self.assertIsNone(deal["original_price"])


class FetchTest(unittest.TestCase):
    def setUp(self):
        main._cache.clear()
        main._inflight.clear()
        main._call_times.clear()
        main._reserved_calls = 0

    def test_cache_never_exceeds_its_cap(self):
        now = time.monotonic()
        for index in range(main.CACHE_MAX_ENTRIES):
            main._cache[("10001", f"keyword-{index}")] = (now, [])

        with patch.object(main, "_request_keyword", return_value=[]) as request:
            self.assertEqual(get_deals(zipcode="10001", categories="Eggs"), {"stores": []})

        request.assert_called_once_with("10001", "eggs")
        self.assertEqual(len(main._cache), main.CACHE_MAX_ENTRIES)
        self.assertNotIn(("10001", "keyword-0"), main._cache)
        self.assertIn(("10001", "eggs"), main._cache)

    def test_budget_answers_429_without_calling_flipp(self):
        main._call_times.extend([time.monotonic()] * main.FLIPP_CALL_LIMIT)

        with patch.object(main, "_request_keyword") as request:
            with self.assertRaises(HTTPException) as caught:
                get_deals(zipcode="10001", categories="Chicken")

        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.detail, "Too many searches right now. Try again in a few minutes.")
        request.assert_not_called()

    def test_concurrent_fetches_of_one_key_make_one_call(self):
        barrier = Barrier(2)
        started = Event()
        release = Event()
        calls = []

        def fake_request(zipcode, keyword):
            calls.append((zipcode, keyword))
            started.set()
            if not release.wait(2):
                raise TimeoutError("test timed out waiting to release Flipp")
            return []

        def fetch():
            barrier.wait()
            return get_deals(zipcode="10001", categories="Eggs")

        with patch.object(main, "_request_keyword", side_effect=fake_request):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(fetch), executor.submit(fetch)]
                try:
                    self.assertTrue(started.wait(2))
                finally:
                    release.set()
                self.assertEqual([future.result(timeout=2) for future in futures], [{"stores": []}, {"stores": []}])

        self.assertEqual(calls, [("10001", "eggs")])

    def test_trickling_flipp_call_times_out_and_next_search_is_fresh(self):
        class Clock:
            now = 0.0

            def monotonic(self):
                return self.now

        class Response:
            def __init__(self, chunks=()):
                self.chunks = iter(chunks)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read1(self, size):
                return next(self.chunks, b"")

        clock = Clock()

        class TricklingResponse(Response):
            def read1(self, size):
                clock.now += 6
                return b"x"

        responses = [TricklingResponse(), Response([b'{"items": []}'])]
        with patch.object(main, "time", clock), patch.object(main, "urlopen", side_effect=responses) as request:
            with self.assertRaises(HTTPException) as caught:
                get_deals(zipcode="10001", categories="Eggs")
            self.assertEqual(caught.exception.status_code, 502)

            self.assertEqual(get_deals(zipcode="10001", categories="Eggs"), {"stores": []})

        self.assertEqual(request.call_count, 2)
        self.assertEqual(main._reserved_calls, 0)
        self.assertNotIn(("10001", "eggs"), main._inflight)

    def test_stale_inflight_entry_gets_a_fresh_budgeted_call(self):
        class Clock:
            now = 0.0

            def monotonic(self):
                return self.now

        clock = Clock()
        with patch.object(main, "time", clock):
            old_fetches, old_leaders = main._plan_fetches("10001", ["eggs"])
            clock.now = main.SEARCH_SECONDS
            new_fetches, new_leaders = main._plan_fetches("10001", ["eggs"])

        self.assertEqual(old_leaders, ["eggs"])
        self.assertEqual(new_leaders, ["eggs"])
        self.assertIsNot(new_fetches["eggs"], old_fetches["eggs"])
        self.assertEqual(main._reserved_calls, 2)
        main._cancel_fetch("10001", "eggs", old_fetches["eggs"])
        main._cancel_fetch("10001", "eggs", new_fetches["eggs"])
        self.assertEqual(main._reserved_calls, 0)

    def test_deadline_releases_unstarted_budget_without_failing_shared_future(self):
        class ManualExecutor:
            def __init__(self, max_workers):
                pass

            def submit(self, function, *args):
                return Future()

            def shutdown(self, wait=False, cancel_futures=False):
                pass

        waiter = ThreadPoolExecutor(max_workers=1)
        shared = []
        followers = []

        def reach_deadline(pending, **kwargs):
            future = next(iter(pending))
            shared.append(future)
            followers.append(waiter.submit(future.result))
            return set(), set()

        try:
            with patch.object(main, "ThreadPoolExecutor", ManualExecutor), patch.object(main, "wait", reach_deadline):
                with self.assertRaises(HTTPException) as caught:
                    get_deals(zipcode="10001", categories="Eggs")

            self.assertEqual(caught.exception.status_code, 502)
            self.assertEqual(main._reserved_calls, 0)
            self.assertNotIn(("10001", "eggs"), main._inflight)
            self.assertFalse(shared[0].done())
            self.assertFalse(followers[0].done())
            shared[0].set_result([])
            self.assertEqual(followers[0].result(timeout=1), [])
        finally:
            for future in shared:
                if not future.done():
                    future.set_result([])
            waiter.shutdown()


class ValidationTest(unittest.TestCase):
    def test_accepts_known_categories_and_deduplicates_them(self):
        self.assertEqual(validate_search("10001", "Chicken,Dairy,Chicken"), ("10001", ["Chicken", "Dairy"]))

    def test_rejects_short_zip_before_fetching(self):
        with self.assertRaises(HTTPException) as caught:
            get_deals(zipcode="123", categories="Chicken")
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.detail, "Zip code must be exactly 5 digits.")

    def test_rejects_unknown_or_empty_categories(self):
        with self.assertRaisesRegex(ValueError, "Unknown categories: Furniture"):
            validate_search("10001", "Furniture")
        with self.assertRaisesRegex(ValueError, "Choose at least one category"):
            validate_search("10001", "")


class DisabledRoutesTest(unittest.TestCase):
    def test_docs_and_unused_categories_are_not_available(self):
        for path in ("/docs", "/redoc", "/openapi.json", "/api/categories"):
            with self.subTest(path=path):
                self.assertEqual(asyncio.run(request_status(path)), 404)


if __name__ == "__main__":
    unittest.main()
