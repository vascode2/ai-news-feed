import unittest
from http.client import IncompleteRead
from unittest.mock import patch

import social_sources as social


NOW = 1_800_000_000.0


class CollectorTests(unittest.TestCase):
    def test_price_guard_and_route(self):
        price = {"price": {"type": "PER_UNIT_MATRIX", "selectors": [{"label": "Route", "key": "route", "in": "body"}], "variants": [{"when": {"route": "lynx"}, "price": {"type": "PER_CALL", "amount": {"value": 0.0004, "currency": "USD"}}}]}}
        self.assertTrue(social.valid_price(price, 0.001, "lynx"))
        self.assertFalse(social.valid_price(price, 0.0001, "lynx"))
        self.assertFalse(social.valid_price(price, 0.001, "other"))
        self.assertFalse(social.valid_price({"price": {"type": "PER_RESULT", "amount": 0}}, 1))
        self.assertFalse(social.valid_price({"price": {"type": "PER_CALL", "amount": 0, "flatFee": 1}}, 1))
        self.assertFalse(social.valid_price({"price": {"type": "PER_CALL", "amount": 0}, "notes": "BYOK"}, 1))

    def test_reddit_input_uses_inspected_location(self):
        schema = {"properties": {"queryParams": {"properties": {"subreddit": {}, "sort": {"enum": ["new", "hot"]}, "limit": {"maximum": 10}}}}}
        self.assertEqual(social.reddit_input(schema, "OpenAI"), {"queryParams": {"subreddit": "OpenAI", "sort": "new", "limit": 10}})
        self.assertIsNone(social.reddit_input({"properties": {}}, "OpenAI"))
        self.assertEqual(social.reddit_input({"body": {"properties": {"subreddit": {}, "sort": {}}}}, "OpenAI"),
                         {"body": {"subreddit": "OpenAI", "sort": "new"}})

    def test_normalization_window_links_and_crossposts(self):
        row = {"url": "https://twitter.com/example/status/123?s=1", "text": "AI https://example.org/p", "createdUtc": NOW, "likeCount": 5}
        item = social.normalize("X", row, NOW)
        self.assertEqual(item["id"], "x:123")
        self.assertEqual(item["url"], "https://x.com/i/status/123")
        self.assertEqual(item["links"], ["https://example.org/p"])
        self.assertEqual(item["engagement"], {"likes": 5})
        linked = social.normalize("X", {**row, "text": "비교 https://www.reddit.com/comments/abc/"}, NOW)
        self.assertEqual(linked["links"], ["https://www.reddit.com/comments/abc/"])
        for ts in (NOW - 86400, NOW + 1):
            self.assertIsNone(social.normalize("X", {**row, "createdUtc": ts}, NOW))
        self.assertIsNone(social.normalize("X", {**row, "text": "https://youtu.be/123"}, NOW))
        self.assertIsNone(social.normalize("X", {**row, "isRetweet": True}, NOW))

    def test_threads_and_reddit_wrappers(self):
        threads = {"thread_items": [{"post": {"code": "Ab_12", "caption": {"text": "AI example"}, "taken_at": NOW, "like_count": 3, "text_post_app_info": {"direct_reply_count": 2}}}]}
        item = social.normalize("Threads", threads, NOW)
        self.assertEqual(item["url"], "https://www.threads.com/t/Ab_12")
        self.assertEqual(item["engagement"]["replies"], 2)
        reddit = {"data": {"permalink": "/r/OpenAI/comments/abc/title/", "title": "Post", "selftext": "Body", "created_utc": NOW, "score": 9, "num_comments": 4, "url": "https://example.org/story"}}
        item = social.normalize("Reddit", reddit, NOW)
        self.assertEqual(item["id"], "reddit:abc")
        self.assertEqual(item["links"], ["https://example.org/story"])
        reddit["data"]["crosspost_parent"] = "t3_original"
        self.assertIsNone(social.normalize("Reddit", reddit, NOW))

    def test_recent_threads_search_keeps_fresh_posts_from_graphql_edges(self):
        latest = {"node": {"thread": {"thread_items": [{"post": {
            "code": "New_123", "caption": {"text": "AI workflow"}, "taken_at": NOW, "like_count": 7,
        }}]}}}
        output = {"data": {"searchResults": {"edges": [latest]}}}
        price = {"price": {"type": "PER_CALL", "amount": {"value": 0.004, "currency": "USD"}}}
        with (patch.object(social, "X_QUERIES", []), patch.object(social, "THREADS_QUERIES", ["AI"]),
              patch.object(social, "subreddits", return_value=[]),
              patch.object(social, "request", return_value=(200, price)),
              patch.object(social, "run", return_value=output) as run):
            collected = social.collect("secret", NOW)
        self.assertEqual([p["id"] for p in collected["posts"]], ["threads:New_123"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[2:4], ("/api/v1/threads/web/search_recent_v2",
                         {"queryParams": {"query": "AI", "start_time": int(NOW - 86400), "end_time": int(NOW)}}))

    def test_threads_uses_recent_creator_posts_if_keyword_search_fails(self):
        post = {"code": "Creator", "caption": {"text": "New post"}, "taken_at": NOW}
        price = {"price": {"type": "PER_CALL", "amount": {"value": 0.002, "currency": "USD"}}}
        with (patch.object(social, "X_QUERIES", []), patch.object(social, "THREADS_QUERIES", ["AI"]),
              patch.object(social, "THREADS_CREATORS", ["example"]), patch.object(social, "subreddits", return_value=[]),
              patch.object(social, "request", return_value=(200, price)),
              patch.object(social, "run", side_effect=[social.ApiError("HTTP 502"), {"posts": [post]}]) as run):
            collected = social.collect("secret", NOW)
        self.assertEqual([p["id"] for p in collected["posts"]], ["threads:Creator"])
        self.assertEqual(collected["sources"]["Threads"], {"ok": 1, "failed": 1})
        self.assertEqual(run.call_args.args[2:4], ("/threads/user-posts", {"queryParams": {"handle": "example", "trim": True}}))

    def test_provider_failure_and_async_polling(self):
        responses = [(202, {"runId": "abc"}), (200, {"status": "RUNNING"}), (200, {"status": "COMPLETED", "providerResponse": {"httpStatus": 200}, "output": []})]
        with patch.object(social, "request", side_effect=responses) as req, patch.object(social.time, "sleep"):
            self.assertEqual(social.run("secret", "p", "/e", {}, 0), [])
            self.assertEqual(req.call_count, 3)
            self.assertEqual(req.call_args_list[0].args[2]["maxCost"], 0)
        with patch.object(social, "request", return_value=(200, {"status": "COMPLETED", "providerResponse": {"httpStatus": 402}})):
            with self.assertRaises(social.ApiError) as error:
                social.run("secret", "p", "/e", {}, 0)
            self.assertTrue(error.exception.stop)

    def test_async_wait_respects_remaining_collection_time(self):
        with (patch.object(social, "request", return_value=(202, {"runId": "abc"})) as req,
              patch.object(social.time, "monotonic", side_effect=[100, 104])):
            with self.assertRaises(social.ApiError) as error:
                social.run("secret", "p", "/e", {}, 0, collection_deadline=106)
        self.assertIn("시간 초과", error.exception.code)
        self.assertEqual(req.call_count, 1)

    def test_truncated_response_is_an_isolated_request_failure(self):
        with patch.object(social.OPENER, "open", side_effect=IncompleteRead(b'{"unfinished":')):
            with self.assertRaises(social.ApiError) as error:
                social.request("secret", "/run", {})
        self.assertFalse(error.exception.stop)

    def test_collection_deduplicates_before_cap_and_stops_on_auth(self):
        inspection = {"price": {"type": "PER_UNIT_MATRIX", "selectors": [{"label": "Route", "key": "route", "in": "body"}], "variants": [{"when": {"route": "lynx"}, "price": {"type": "PER_CALL", "amount": {"value": 0.0004, "currency": "USD"}}}]}}
        post = {"url": "https://x.com/a/status/1", "text": "AI", "createdUtc": NOW}
        with patch.object(social, "request", return_value=(200, inspection)), patch.object(social, "run", side_effect=[[post, post], social.ApiError("HTTP 402", True)]) as run:
            result = social.collect("secret", NOW)
        self.assertEqual(len(result["posts"]), 1)
        self.assertEqual(result["sources"]["X"], {"ok": 1, "failed": 1})
        self.assertEqual(result["sources"]["Threads"], {"ok": 0, "failed": 0})
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
