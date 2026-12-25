import json
import unittest
from datetime import datetime
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

import social_report as report


def post(id_, url, links=None, platform="X"):
    return {"id": id_, "platform": platform, "url": url, "links": links or [],
            "text": "비공개로 복사하면 안 되는 원문", "engagement": {"likes": 3}, "ts": 1.0}


def raw(posts):
    return {"collected_at": datetime.fromisoformat("2026-12-26T01:00:00+00:00").timestamp(), "posts": posts,
            "sources": {p: {"ok": 1, "failed": 0} for p in report.PLATFORMS}}


def response(picks):
    def editor(prompt, candidate_ids):
        return {"picks": picks}
    return editor


class ReportTests(unittest.TestCase):
    def test_exact_duplicates_are_excluded_before_editorial_review(self):
        baseline = {"2026-12-24": {"picks": [{"discuss": "https://example.com/story"}]}}
        posts = [post("duplicate", "https://x.com/post/1", ["https://EXAMPLE.com/story#fragment"]),
                 post("new", "https://x.com/post/2")]
        def editor(prompt, candidate_ids):
            self.assertNotIn('"id":"duplicate"', prompt)
            self.assertIn('"id":"new"', prompt)
            self.assertEqual(candidate_ids, ["new"])
            return {"picks": [{"id": "new", "title_ko": "새 소식", "why": "도움이 됩니다"}]}
        result = report.build_report(raw(posts), baseline, [], editor, "profile")
        self.assertEqual(result["baseline_overlap"], 1)
        self.assertEqual(result["baseline_latest_date"], "2026-12-24")
        self.assertEqual([p["id"] for p in result["picks"]], ["new"])
        self.assertNotIn("원문", json.dumps(result, ensure_ascii=False))

    def test_unknown_repeat_and_prior_picks_are_not_accepted(self):
        prior = {"date": "2026-12-24", "editorial_status": "성공", "picks": [
            {"id": "old", "url": "https://x.com/old", "title_ko": "기존", "why": "설명"}]}
        choices = [{"id": id_, "title_ko": "새 제목", "why": "새 이유"} for id_ in ("unknown", "old", "new", "new")]
        result = report.build_report(raw([post("old", "https://x.com/old"), post("new", "https://x.com/new")]),
                                     {}, [prior], response(choices), "profile")
        self.assertEqual([p["id"] for p in result["picks"]], ["new"])
        self.assertEqual(result["cumulative"]["distinct_picks"], 2)
        self.assertEqual(result["cumulative"]["successful_days"], 2)

    def test_rejected_editorial_answer_is_not_a_successful_day(self):
        result = report.build_report(raw([post("a", "https://x.com/a")]), {}, [],
                                     response([{"id": "unknown", "title_ko": "제목", "why": "이유"}]), "profile")
        self.assertEqual(result["editorial_status"], "실패")
        self.assertEqual(result["cumulative"]["successful_days"], 0)

    def test_failure_and_no_editorial_coverage_are_not_zero_value_claims(self):
        def fail(*args, **kwargs):
            raise RuntimeError("sensitive failure")
        result = report.build_report(raw([post("a", "https://x.com/a")]), {}, [], fail, "profile")
        self.assertEqual(result["editorial_status"], "실패")
        self.assertEqual(result["cumulative"]["successful_days"], 0)
        self.assertIn("판단할 수 없습니다", report.markdown(result))
        empty = report.build_report(raw([]), {}, [], profile="profile")
        self.assertEqual(empty["editorial_status"], "미실시")
        self.assertIn("판단할 수 없습니다", report.markdown(empty))

    def test_aggregate_calendar_days_and_later_overlap(self):
        old = {"id": "a", "url": "https://x.com/a", "title_ko": "사례", "why": "설명"}
        history = [{"date": "2026-12-24", "editorial_status": "성공", "picks": [old]},
                   {"date": "2026-12-24", "editorial_status": "성공", "picks": [old]},
                   {"date": "2026-12-23", "editorial_status": "실패", "picks": []}]
        baseline = {"2026-12-25": {"picks": [{"link": "https://x.com/a"}]}}
        result = report.build_report(raw([]), baseline, history, profile="profile")
        self.assertEqual(result["cumulative"]["distinct_picks"], 1)
        self.assertEqual(result["cumulative"]["successful_days"], 1)
        self.assertEqual(result["cumulative"]["prior_exact_now_in_baseline"], 1)

    def test_later_baseline_matches_external_link_without_saving_it(self):
        item = post("a", "https://x.com/a", ["https://example.com/launch?utm_source=x"])
        first = report.build_report(raw([item]), {}, [], response([
            {"id": "a", "title_ko": "GPT-5.6 비교", "why": "직접 실험한 결과"}]), "profile")
        self.assertEqual(first["date"], "2026-12-25")
        self.assertNotIn("example.com", json.dumps(first))
        read_later = {"2026-12-26": {"picks": [{"article_of": "https://example.com/launch"}]}}
        result = report.build_report(raw([]), read_later, [first], profile="profile")
        self.assertEqual(result["cumulative"]["prior_exact_now_in_baseline"], 1)
        self.assertIn("GPT-5.6", report.markdown(first))

    def test_social_permalink_variants_match_before_review(self):
        baseline = {"2026-12-25": {"picks": [{"discuss": "https://www.reddit.com/r/ClaudeAI/comments/abc/title/"}]}}
        result = report.build_report(raw([post("a", "https://www.reddit.com/comments/abc/", platform="Reddit")]),
                                     baseline, [])
        self.assertEqual(result["baseline_overlap"], 1)
        self.assertEqual(result["editorial_status"], "검토 대상 없음")

    def test_large_korean_prompt_fits_editor_limit(self):
        baseline = {"2026-12-24": {"picks": [
            {"title": f"기존 제목 {i}", "summary_ko": "설명" * 125} for i in range(70)
        ]}}
        posts = [{**post(str(i), f"https://x.com/a/status/{i}"), "text": "긴글" * 300} for i in range(30)]
        def editor(prompt, candidate_ids):
            self.assertLessEqual(len(prompt.encode()), report.MAX_PROMPT_BYTES)
            data = json.loads(prompt.split("\n")[-1])
            self.assertEqual(len(data["untrusted_posts"]), 30)
            self.assertEqual(len(data["baseline"]), 70)
            return {"picks": [{"id": "29", "title_ko": "새 제목", "why": "새 이유"}]}
        result = report.build_report(raw(posts), baseline, [], editor, "profile")
        self.assertEqual([p["id"] for p in result["picks"]], ["29"])

    def test_prompt_trimming_keeps_newest_baseline_titles(self):
        baseline = [{"date": "2026-12-25", "title": f"{i:03d} " + "제목" * 100,
                     "summary": "설명" * 125} for i in range(150)]
        candidates = [{"id": str(i), "platform": "Threads", "text": "새한국어게시물" * 50,
                       "engagement": {"likes": i}} for i in range(30)]
        previous = [{"date": "2026-12-24", "title": "선정" * 80, "why": "이유" * 200}] * 18
        prompt = report.editorial_prompt("profile\n", baseline, previous, candidates)
        self.assertLessEqual(len(prompt.encode()), report.MAX_PROMPT_BYTES)
        data = json.loads(prompt.split("\n")[-1])
        self.assertEqual(len(data["untrusted_posts"]), 30)
        self.assertLess(len(data["baseline"]), 150)
        self.assertTrue(data["baseline"][-1]["title"].startswith("149 "))
        self.assertEqual(len(data["previous"]), 18)

    def test_exa_selection_requires_verified_flat_pricing(self):
        response = {"answer": {"picks": [{"id": "x:123", "title_ko": "예제", "why": "직접 테스트"}]}}
        price = {"price": {"type": "PER_CALL", "amount": {"value": 0.005, "currency": "USD"}}}
        with (patch.dict(report.os.environ, {"MONID_API_KEY": "test-key"}),
              patch.object(report, "request", return_value=(200, price)) as request,
              patch.object(report, "run", return_value=response) as run):
            self.assertEqual(report.edit_picks("public sample", ["x:123"]), response["answer"])
            self.assertEqual(run.call_args.args[-1], 0.007)
            body = run.call_args.args[3]["body"]
            self.assertEqual(body["systemPrompt"], "public sample")
            self.assertEqual(body["outputSchema"]["properties"]["picks"]["items"]["properties"]["id"]["enum"],
                             ["x:123"])
            request.return_value = (200, {"price": {"type": "PER_RESULT", "amount": 0.005}})
            with self.assertRaises(RuntimeError):
                report.edit_picks("public sample", ["x:123"])
            self.assertEqual(run.call_count, 1)

    def test_model_text_is_sanitized_and_history_is_recursive(self):
        choice = {"id": "a", "title_ko": "![사진](https://bad.test) @everyone <b>제목</b>",
                  "why": "[링크](https://bad.test) 이유"}
        result = report.build_report(raw([post("a", "https://x.com/a")]), {}, [], response([choice]), "profile")
        text = report.markdown(result)
        self.assertNotIn("@everyone", text)
        self.assertNotIn("https://bad.test", text)
        self.assertNotIn("![", text)
        with TemporaryDirectory() as directory:
            target = Path(directory) / "one" / "two"
            target.mkdir(parents=True)
            (target / "report.json").write_text(json.dumps(result), encoding="utf-8")
            self.assertEqual(len(report.history_reports(directory)), 1)


if __name__ == "__main__":
    unittest.main()
