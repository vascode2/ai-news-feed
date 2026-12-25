import json
import unittest
from unittest.mock import Mock, patch

import feedback
import social_editor as editor


def post(ident="123", platform="X", text="This was a hands-on test with local agents", links=(), likes=1):
    path = {"X": "https://x.com/i/status/", "Threads": "https://www.threads.com/t/",
            "Reddit": "https://www.reddit.com/comments/"}[platform]
    return {"id": f"{platform.lower()}:{ident}", "platform": platform, "url": path + ident, "ts": 100.0,
            "text": text, "links": list(links), "engagement": {"likes": likes}}


def choice(key, title="로컬 에이전트 실험"):
    return {"id": key, "title_ko": title, "why": "실제 결과를 비교했어요. https://example.com/untrusted"}


class SocialEditorTests(unittest.TestCase):
    def test_uses_normalized_links_to_skip_published_and_repeated_stories(self):
        previously = {"discuss": "https://old.reddit.com/r/example/comments/abc/topic/?utm_medium=email"}
        linked = post("123", links=["https://example.com/launch?utm_source=x"], likes=90)
        duplicate = post("124", links=["https://example.com/launch"])
        candidates = [linked, duplicate, post("abc", "Reddit"), post("ghi", "Threads")]
        model = Mock(return_value={"picks": [choice("x:123"), choice("x:124"), choice("threads:ghi", "다른 사례")]})
        picks = editor.pick_posts(candidates, [previously], "Base profile", model, None, lambda _: 0)
        self.assertEqual(model.call_args.args[1], ["x:123", "threads:ghi"])
        self.assertEqual([p["source"] for p in picks], ["소셜 · X", "소셜 · Threads"])
        self.assertNotIn("untrusted", json.dumps(picks))
        self.assertNotIn("hands-on", json.dumps(picks))
        self.assertRegex(picks[0]["id"], r"^[a-f0-9]{16}$")

    def test_local_feedback_ranks_similar_posts_without_exporting_votes(self):
        votes = [{"vote": "up", "reason": "topic", "title": "parallel coding agents"},
                 {"vote": "down", "reason": "source", "publisher": "x.com"}]
        posts = [post("101", "X", "parallel coding agents workflow", likes=1),
                 post("102", "X", "A launch announcement got many likes", likes=2000)]
        model = Mock(return_value=None)
        with patch.object(editor, "monid_editor", return_value={"picks": [choice("x:101")]}) as fallback:
            picks = editor.pick_posts(posts, [], "Base profile", model, "test-key", feedback.social_priority(votes))
        self.assertEqual(picks[0]["link"], "https://x.com/i/status/101")
        _, prompt, ids = fallback.call_args.args
        self.assertEqual(ids, ["x:101", "x:102"])
        self.assertNotIn('"vote"', prompt)
        self.assertNotIn('"publisher"', prompt)

    def test_empty_editor_response_does_not_trigger_billing(self):
        with patch.object(editor, "monid_editor") as fallback:
            picks = editor.pick_posts([post()], [], "Base", Mock(return_value={"picks": []}), "key", lambda _: 0)
        self.assertEqual(picks, [])
        fallback.assert_not_called()

    def test_fallback_prices_and_selection_ids_are_bounded(self):
        price = {"price": {"type": "PER_CALL", "amount": {"value": 0.005, "currency": "USD"}}}
        with (patch.object(editor.social_sources, "request", side_effect=[(200, price), (200, {})]),
              patch.object(editor.social_sources, "run", return_value={"answer": '{"picks":[]}'}) as run):
            self.assertEqual(editor.monid_editor("key", "public prompt", ["x:123"]), {"picks": []})
            self.assertIsNone(editor.monid_editor("key", "public prompt", ["x:123"]))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[-1], 0.007)
        body = run.call_args.args[3]["body"]
        self.assertEqual(body["outputSchema"]["properties"]["picks"]["items"]["properties"]["id"]["enum"], ["x:123"])
        self.assertEqual(body["systemPrompt"], "public prompt")

    def test_rejects_a_non_platform_link_and_uncollected_id(self):
        unsafe = {**post(), "url": "https://x.com.example.test/i/status/123"}
        edit = Mock(return_value={"picks": [choice("x:123")]})
        result = editor.pick_posts([unsafe, post("456")], [], "Base", edit, None, lambda _: 0)
        self.assertEqual(edit.call_args.args[1], ["x:456"])
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
