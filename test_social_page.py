import subprocess
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import social_page


START = date(2026, 12, 26)


def report(day='2026-12-26', picks=(), status='성공'):
    return {
        'date': day, 'baseline_latest_date': '2026-12-22', 'baseline_overlap': 1,
        'editorial_status': status, 'picks': list(picks),
        'counts': {'X': 25, 'Threads': 0, 'Reddit': 0},
        'sources': {'X': {'ok': 1, 'failed': 1}, 'Threads': {'ok': 0, 'failed': 1},
                    'Reddit': {'ok': 0, 'failed': 0}},
        'cumulative': {'distinct_picks': 3, 'prior_exact_now_in_baseline': 2, 'successful_days': 1},
    }


class SocialPageTests(unittest.TestCase):
    def test_waiting_state_does_not_claim_zero_recommendations(self):
        with patch.object(social_page.subprocess, 'check_output') as gh:
            reports = social_page.fetch_reports('owner/repo', START, date(2026, 12, 25))
        gh.assert_not_called()
        result = social_page.page(reports, START, date(2026, 12, 25))
        self.assertIn('2026-12-26 ~ 2027-01-01', result)
        self.assertIn('아직 정식 비교 결과가 없어요', result)
        self.assertNotIn('추가로 추천한 글이 없어요', result)

    def test_daily_and_cumulative_results_remain_distinct_from_failures(self):
        result = social_page.page([report('2026-12-27', status='실패'), report()], START, date(2026, 12, 27))
        self.assertLess(result.index('datetime="2026-12-27"'), result.index('datetime="2026-12-26"'))
        self.assertIn('<dt>추가 추천</dt><dd>3건</dd>', result)
        self.assertIn('<dt>Threads</dt><dd>수집 실패</dd>', result)
        self.assertIn('<dt>Reddit</dt><dd>수집하지 않음</dd>', result)
        self.assertIn('25건 · 요청 1회 실패', result)
        self.assertIn('비교를 마치지 못해', result)
        self.assertIn('추가로 추천한 글이 없어요', result)

    def test_recommendations_publish_only_escaped_summaries_and_public_post_links(self):
        pick = {'title_ko': '좋은 <script>제목', 'why': '<img src=x> & 이유',
                'platform': 'X', 'url': 'https://x.com/i/status/123?tracking=secret', 'text': 'RAW_SOURCE_TEXT',
                'engagement': {'views': 1500, '<script>': 100, 'likes': '<img src=x>'}}
        blocked = {**pick, 'title_ko': '차단 대상', 'url': 'https://x.com.evil.test/i/status/456'}
        invalid = {**pick, 'title_ko': '잘못된 주소', 'url': 'https://[broken'}
        result = social_page.page([report(picks=[pick, blocked, invalid])], START, START)
        self.assertIn('href="https://x.com/i/status/123"', result)
        self.assertIn('좋은 &lt;script&gt;제목', result)
        self.assertIn('&lt;img src=x&gt; &amp; 이유', result)
        self.assertIn('조회 1,500', result)
        for text in ('tracking=secret', 'RAW_SOURCE_TEXT', 'evil.test', '차단 대상', '잘못된 주소', '<script>'):
            self.assertNotIn(text, result)

    def test_republication_keeps_the_news_and_rss_and_adds_one_link(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            index, rss = root / 'index.html', root / 'feed.xml'
            index.write_text('<h1>AI 추천 뉴스</h1>' + social_page.NEWS_NAV + '<h2>기사</h2>', encoding='utf-8')
            rss.write_bytes(b'<rss>original</rss>')
            social_page.publish(root, social_page.page([], START, START))
            social_page.publish(root, social_page.page([report()], START, START))
            news = index.read_text(encoding='utf-8')
            self.assertEqual(news.count('href="social.html"'), 1)
            self.assertIn('<a href=feed.xml>RSS</a>', news)
            self.assertIn('<h2>기사</h2>', news)
            self.assertEqual(rss.read_bytes(), b'<rss>original</rss>')
            self.assertIn('누적 비교', (root / 'social.html').read_text(encoding='utf-8'))
            self.assertFalse(list(root.glob('*.json')))

    def test_failure_and_expiry_are_distinct_from_not_yet_available(self):
        with (patch.object(social_page, 'fetch_report', return_value=None),
              patch.object(social_page, 'fetch_reports', side_effect=subprocess.CalledProcessError(1, 'gh'))):
            broken = social_page.prepare_page('owner/repo', str(START), START)
        self.assertIn('지금은 비교 결과를 불러올 수 없어요', broken)
        self.assertNotIn('아직 정식 비교 결과가 없어요', broken)
        expired = social_page.page([], START, date(2027, 1, 16))
        self.assertIn('비교 기간이 끝났고', expired)
        self.assertNotIn('아직 정식 비교 결과가 없어요', expired)

    def test_preview_is_visible_before_trial_and_never_enters_trial_totals(self):
        sample = report('2026-12-25', picks=[{
            'platform': 'Threads', 'url': 'https://www.threads.com/t/Test', 'title_ko': '테스트 추천', 'why': '비교 예시',
        }])
        sample['cumulative']['distinct_picks'] = 99
        with patch.object(social_page, 'fetch_report', return_value=sample) as preview:
            before = social_page.prepare_page('owner/repo', str(START), date(2026, 12, 25))
        preview.assert_called_once_with('owner/repo', 'monid-preview-report', '.event == "workflow_dispatch"')
        self.assertIn('테스트 비교', before)
        self.assertIn('기존 뉴스 보기', before)
        self.assertIn('테스트 추천', before)
        self.assertIn('정식 7일 집계에는 포함되지 않아요', before)
        self.assertIn('아직 정식 비교 결과가 없어요', before)
        self.assertNotIn('누적 비교', before)
        with (patch.object(social_page, 'fetch_report', return_value=sample),
              patch.object(social_page, 'fetch_reports', return_value=[report()])):
            after = social_page.prepare_page('owner/repo', str(START), START)
        self.assertIn('<dt>추가 추천</dt><dd>3건</dd>', after)
        self.assertNotIn('99건', after)
        self.assertLess(after.index('누적 비교'), after.index('테스트 비교'))

    def test_malformed_preview_does_not_hide_the_trial(self):
        with (patch.object(social_page, 'fetch_report', return_value={'date': str(START)}),
              patch.object(social_page, 'fetch_reports', return_value=[report()])):
            result = social_page.prepare_page('owner/repo', str(START), START)
        self.assertIn('누적 비교', result)
        self.assertNotIn('테스트 비교', result)

    def test_downloader_only_requests_trial_dates_and_rejects_other_workflows(self):
        with patch.object(social_page.subprocess, 'check_output', return_value='') as gh:
            self.assertEqual(social_page.fetch_reports('owner/repo', START, date(2027, 1, 9)), [])
        self.assertEqual([call.args[0][-3] for call in gh.call_args_list], [
            'name=monid-trial-report-2027-01-01', 'name=monid-trial-report-2026-12-31',
            'name=monid-trial-report-2026-12-30', 'name=monid-trial-report-2026-12-29',
            'name=monid-trial-report-2026-12-28', 'name=monid-trial-report-2026-12-27',
            'name=monid-trial-report-2026-12-26',
        ])
        with patch.object(social_page.subprocess, 'check_output', side_effect=['123', '.github/workflows/other.yml']):
            with self.assertRaisesRegex(ValueError, 'Unexpected workflow'):
                social_page.fetch_reports('owner/repo', START, START)


if __name__ == '__main__':
    unittest.main()
