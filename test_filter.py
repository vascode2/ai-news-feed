import io
import json
import os
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import filter as news
import feedback


def item(id_, link, score=8):
    return {"id": id_, "link": link, "score": score, "ts": news.NOW, "source": "Test",
            "title": id_, "title_ko": id_, "summary": f"Summary of {id_}"}


class FeedTests(unittest.TestCase):
    def test_feedback_links_are_in_rss_and_site_with_a_catalogue(self):
        id_ = "0123456789abcdef"
        article = item(id_, "https://www.example.com/story")
        article["title_ko"] = "Feedback article"
        with TemporaryDirectory() as tmp, patch.multiple(
                news, PUB=tmp, FEEDBACK_URL="https://feedback.example.com"):
            news.write_outputs({"2026-12-19": {"picks": [article], "ts": news.NOW}})
            content = ET.parse(Path(tmp) / "feed.xml").findtext("channel/item/{*}encoded")
            menu = f"https://feedback.example.com/vote?id={id_}"
            self.assertIn(f'href="{menu}"', content)
            self.assertIn('>⋯</a></h3>', content)
            self.assertNotIn("&amp;vote=", content)
            self.assertNotIn("aria-controls", content)
            web_pages = ("index.html", "d/2026-12-19.html", f"a/{id_}.html")
            for page in web_pages:
                html = (Path(tmp) / page).read_text()
                script_prefix = "../" if "/" in page else ""
                self.assertEqual(html.count(f'href="{menu}"'), 1)
                self.assertNotIn("👍 좋아요", html)
                self.assertNotIn("👎 싫어요", html)
                self.assertIn('aria-controls="feedback-menu"', html)
                self.assertIn('<dialog id="feedback-menu"', html)
                self.assertIn('aria-label="기사 피드백 더보기"', html)
                self.assertIn('title="이런 기사 더 보기"><span aria-hidden="true">👍</span>', html)
                self.assertIn('title="이런 기사 덜 보기"><span aria-hidden="true">👎</span>', html)
                self.assertIn(f'src="{script_prefix}feedback-menu.js?v=3"', html)
                self.assertIn(f'data-feedback-item="{id_}"', html)
            catalogue = json.loads((Path(tmp) / "feedback-articles.json").read_text())
            self.assertEqual(catalogue[id_]["publisher"], "example.com")

    def test_recent_votes_supply_article_and_reason_to_selection(self):
        votes = [{"vote": "down", "reason": "source", "publisher": "example.com", "title": "A news item"}]
        with patch.object(feedback.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(votes).encode())) as fetch:
            examples = feedback.recent_votes("https://feedback.example.com", "test-token")
            profile = "Base preferences" + feedback.selection_profile(examples)
            request = fetch.call_args.args[0]
            self.assertEqual(request.full_url, "https://feedback.example.com/export")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
            self.assertEqual(request.get_header("User-agent"), "ai-news-feed/1.0")
            self.assertTrue(profile.startswith("Base preferences"))
            self.assertIn('"reason": "source"', profile)
            self.assertIn('"publisher": "example.com"', profile)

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

    def test_social_only_edition_is_votable_and_can_later_add_ordinary_news(self):
        raw = "UNPUBLISHED_SOCIAL_POST_TEXT"
        post = {"id": "reddit:abc", "platform": "Reddit", "url": "https://www.reddit.com/comments/abc/",
                "text": raw, "ts": news.NOW, "engagement": {"score": 50},
                "links": ["https://example.com/linked-announcement?utm_source=reddit"]}
        vote = {"vote": "up", "reason": "topic", "title": "PRIVATE_FEEDBACK_MARKER"}
        ordinary = {**item("ordinary", "https://example.com/story"), "summary_ko": "다른 뉴스"}
        duplicate = item("reddit-duplicate", "https://old.reddit.com/r/test/comments/abc/a-title/")
        linked = item("linked-announcement", "https://example.com/linked-announcement")
        timestamp = news.datetime.now(news.TZ).date().isoformat()

        def answer(stage, prompt, key, check, tier):
            self.assertEqual(stage, "social")
            self.assertIn(vote["title"], prompt)
            self.assertIn(raw, prompt)
            self.assertNotIn("MONID_API_KEY", os.environ)
            return {"picks": [{"id": post["id"], "title_ko": "실사용 사례", "why": "테스트 결과를 공유했어요."}]}, "test"

        with TemporaryDirectory() as tmp, patch.multiple(
                news, DATA=tmp, PUB=f"{tmp}/public", ART=f"{tmp}/articles", FORCE_DIGEST=True,
                FEEDBACK_URL="https://feedback.example.com", collect=Mock(return_value=[]),
                ask_json=Mock(side_effect=answer), stage2=Mock(return_value=[ordinary]),
                stage1=Mock(), day_brief=Mock(return_value=""), fetch_article=Mock(return_value=("<p>기사</p>", "full"))), \
                patch.object(news.feedback, "recent_votes", return_value=[vote]), \
                patch.dict(os.environ, {"SOCIAL_INPUT": f"{tmp}/social.json", "MONID_API_KEY": "test-key"}):
            news.save("social.json", {"posts": [post], "sources": {}})
            news.main()
            social, = news.load("digests.json", None)[timestamp]["picks"]
            sid = social["id"]
            news.fetch_article.assert_not_called()
            self.assertEqual(social["summary_ko"], "테스트 결과를 공유했어요.")

            (Path(tmp) / "social.json").unlink()
            news.save("candidates.json", {candidate["id"]: candidate for candidate in (ordinary, duplicate, linked)})
            news.collect.return_value = [duplicate, linked]
            news.main()
            self.assertEqual(list(news.stage2.call_args.args[0]), [ordinary["id"]])
            self.assertEqual(news.stage1.call_args.args[0], [])
            digest = news.load("digests.json", None)[timestamp]
            self.assertEqual([row["id"] for row in digest["picks"]], ["ordinary", sid])
            path = Path(news.PUB)
            feed = ET.parse(path / "feed.xml")
            self.assertEqual(len(feed.findall("channel/item")), 1)
            content = feed.findtext("channel/item/{*}encoded")
            self.assertIn("실사용 사례", content)
            self.assertIn(f"/vote?id={sid}", content)
            detail = (path / "a" / f"{sid}.html").read_text()
            self.assertIn(post["url"], detail)
            self.assertIn(f"/vote?id={sid}", detail)
            self.assertNotIn(raw, detail)
            self.assertNotIn(vote["title"], (path / "feedback-articles.json").read_text())
            self.assertEqual(json.loads((path / "feedback-articles.json").read_text())[sid]["publisher"], "reddit.com")
            self.assertNotIn(raw, json.dumps(digest))
            self.assertNotIn(linked["link"], json.dumps(digest))
            self.assertNotIn(raw, content)

    def test_news_redirect_is_resolved_before_comparing_social_posts(self):
        article = item("redirect", "https://news.google.com/rss/articles/example")
        original = "https://example.com/original-news"
        post = {"id": "x:123", "platform": "X", "url": "https://x.com/i/status/123",
                "text": "The same launch", "ts": news.NOW, "engagement": {"likes": 111}, "links": [original]}
        with TemporaryDirectory() as tmp, patch.multiple(
                news, DATA=tmp, PUB=f"{tmp}/public", FORCE_DIGEST=True, collect=Mock(return_value=[]),
                stage2=Mock(return_value=[article]), ask_json=Mock(), enrich=Mock(),
                resolve=Mock(return_value={**article, "link": original, "resolved": True})), \
                patch.object(news, "social_posts", return_value=[post]):
            news.save("candidates.json", {article["id"]: article})
            news.main()
            news.resolve.assert_called_once_with(article)
            news.ask_json.assert_not_called()
            rss = ET.parse(Path(news.PUB) / "feed.xml")
            self.assertEqual(len(rss.findall("channel/item")), 1)
            self.assertNotIn("소셜", rss.findtext("channel/item/{*}encoded"))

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
            news.main()
            stage2.assert_called_once()
            self.assertEqual(news.load("candidates.json", None), {overflow["id"]: overflow})


if __name__ == "__main__":
    unittest.main()
