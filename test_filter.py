import json
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import filter as news


def item(id_, link, score=8):
    return {"id": id_, "link": link, "score": score, "ts": news.NOW, "source": "Test",
            "title": id_, "title_ko": id_, "summary": f"Summary of {id_}"}


class FeedTests(unittest.TestCase):
    def test_collect_skips_youtube_links_from_other_feeds(self):
        entries = [item("Video", "https://m.youtube.com/shorts/example"),
                   item("Short link", "https://youtu.be/example"),
                   item("Article", "https://example.com/shorts/youtube.com")]
        with patch.object(news, "feeds", return_value=[("News", "https://example.com/rss")]), \
                patch.object(news, "feed_entries", return_value=entries):
            self.assertEqual([entry["title"] for entry in news.collect({})], ["Article"])

    def test_digest_drops_existing_and_resolved_youtube_links(self):
        direct = item("Direct video", "https://www.youtube.com/watch?v=example")
        redirect = item("Redirected video", "https://news.hada.io/topic?id=123")
        article = item("Kept article", "https://example.com/news")

        def resolve(entry):
            if entry == redirect:
                return {**entry, "link": "https://youtu.be/example"}
            return entry

        with TemporaryDirectory() as tmp, patch.multiple(
                news, DATA=tmp, ART=f"{tmp}/articles", PUB=f"{tmp}/public", FORCE_DIGEST=False,
                collect=Mock(return_value=[]), enrich=Mock(), resolve=Mock(side_effect=resolve)):
            news.save("digests.json", {"2026-12-19": {
                "ts": news.NOW, "picks": [direct, redirect, article], "brief": "Old brief mentioning the videos"}})
            news.save("candidates.json", {direct["id"]: direct})
            news.main()
            self.assertEqual(news.load("candidates.json", None), {})
            self.assertEqual(news.load("digests.json", None)["2026-12-19"]["picks"], [article])
            feed = ET.parse(Path(news.PUB) / "feed.xml")
            self.assertEqual(feed.findtext("channel/item/description"), "Kept article")
            self.assertEqual([page.stem for page in (Path(news.PUB) / "a").iterdir()], [article["id"]])

    def test_stage1_falls_back_after_invalid_scores_and_items(self):
        candidate = item("x", "https://example.com/article")
        first = Mock(side_effect=[('{"items":[{"id":"x","score":"8/10"}]}', None),
                                  ('{"items":[null]}', None)])
        second = Mock(return_value=(json.dumps({"items": [{"id": "x", "score": 8}]}), None))
        seen, candidates = {}, {}
        with patch.multiple(news, ORDER=["copilot", "claude"], RUNNERS={"copilot": first, "claude": second},
                            available=Mock(return_value=True), USAGE=[]):
            news.stage1([candidate], "", seen, candidates)
        self.assertEqual(first.call_count, 2)
        second.assert_called_once()
        self.assertEqual(candidates["x"]["score"], 8)
        self.assertIn("x", seen)

    def test_candidates_outside_the_stage2_limit_stay_pending(self):
        overflow = item("overflow", "https://example.com/overflow", score=6)
        candidates = {str(i): item(str(i), f"https://example.com/{i}")
                      for i in range(news.MAX_STAGE2_PER_DIGEST)}
        stage2 = Mock(return_value=[])
        with TemporaryDirectory() as tmp, patch.multiple(
                news, DATA=tmp, PUB=f"{tmp}/public", FORCE_DIGEST=True,
                collect=Mock(return_value=[]), enrich=Mock(), stage2=stage2):
            news.save("candidates.json", {**candidates, overflow["id"]: overflow})
            news.main()
            self.assertEqual(stage2.call_args.args[0], candidates)
            self.assertEqual(news.load("candidates.json", None), {overflow["id"]: overflow})


if __name__ == "__main__":
    unittest.main()
