"""Publish only the social trial's summaries and public permalinks alongside the news site."""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from social_report import PLATFORMS, TRIAL_TZ

NEWS_NAV = '<p class=meta><a href=feed.xml>RSS</a></p>'
SOCIAL_NAV = (NEWS_NAV + '<p><a href="social.html" class="social-compare" style="display:inline-flex;'
              'align-items:center;min-height:3.5rem;padding:0 1.25rem;border-radius:.65rem;'
              'background:#1752ae;color:#fff;font-size:1.125rem;font-weight:700;text-decoration:none">'
              '소셜 비교 결과 <span aria-hidden="true">&nbsp;→</span></a></p>')
PERMALINKS = {
    'X': ('x.com', r'/i/status/[0-9]+'),
    'Threads': ('www.threads.com', r'/t/[A-Za-z0-9_-]+'),
    'Reddit': ('www.reddit.com', r'/comments/[A-Za-z0-9]+/?'),
}
METRICS = {'views': '조회', 'likes': '좋아요', 'reposts': '재게시', 'bookmarks': '저장',
           'replies': '답글', 'comments': '댓글', 'score': '점수'}
CSS = '''
:root{color-scheme:light dark;--border:#d4d7df;--link:#1457bf}
body{font:16px/1.6 system-ui,sans-serif;max-width:46rem;margin:auto;padding:16px;overflow-wrap:anywhere}
a{color:var(--link)}h1{font-size:1.5rem}h2{font-size:1.2rem}h3{font-size:1.05rem}
article,.totals{border:1px solid var(--border);border-radius:10px;padding:0 1rem;margin:1rem 0}
dl{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:.35rem 1rem}dd{margin:0}
@media(prefers-color-scheme:dark){:root{--border:#4a5260;--link:#91bbff}}
'''


def public_link(pick):
    rule = PERMALINKS.get(pick['platform'])
    if not rule:
        return ''
    try:
        url = urlsplit(pick['url'])
    except ValueError:
        return ''
    host, path = rule
    if url.scheme == 'https' and url.netloc == host and re.fullmatch(path, url.path):
        return f'https://{host}{url.path}'
    return ''


def day_section(report, preview=False):
    day = escape(report['date'])
    baseline = escape(report['baseline_latest_date'] or '확인 불가')
    status = report['editorial_status']
    counts = []
    for platform in PLATFORMS:
        source = report['sources'][platform]
        if source['ok']:
            detail = f"{int(report['counts'][platform])}건"
            if source['failed']:
                detail += f" · 요청 {int(source['failed'])}회 실패"
        else:
            detail = '수집 실패' if source['failed'] else '수집하지 않음'
        counts.append(f'<dt>{platform}</dt><dd>{detail}</dd>')
    label = '테스트 비교 · ' if preview else ''
    header = (f'<h2>{label}<time datetime="{day}">{day}</time></h2>'
              + ('<p>정식 7일 집계에는 포함되지 않아요.</p>' if preview else '')
              + f'<dl>{"".join(counts)}</dl><p><a href="./">기존 뉴스 보기</a> · 최신 날짜: {baseline} · '
              f'같은 링크 {int(report["baseline_overlap"])}건</p>')
    cards = []
    for pick in report['picks']:
        link = public_link(pick)
        if link:
            metrics = ' · '.join(f'{METRICS[key]} {value:,}' for key, value in pick.get('engagement', {}).items()
                                 if key in METRICS and type(value) is int)
            reaction = f'<p><small>{metrics}</small></p>' if metrics else ''
            cards.append(f'<li><h3><a href="{escape(link)}">{escape(pick["title_ko"])}</a></h3>'
                         f'<p>{escape(pick["platform"])} · {escape(pick["why"])}</p>{reaction}</li>')
    if cards:
        body = f'<p><strong>새로 발견한 글</strong></p><ul>{"".join(cards)}</ul>'
    elif status in {'성공', '검토 대상 없음'}:
        body = '<p>수집된 글 중 추가로 추천한 글이 없어요.</p>'
    else:
        body = '<p>비교를 마치지 못해 추가 추천 여부를 확인할 수 없어요.</p>'
    return f'<article>{header}{body}</article>'


def page(reports, start, today, unavailable=False, preview_html=''):
    title = '소셜 비교 결과'
    header = ('<nav aria-label="뉴스 탐색"><a href="./">← AI 추천 뉴스</a></nav>'
              f'<main><h1>{title}</h1><p>X·Threads·Reddit의 최근 24시간 글에서 기존 뉴스에 없던 읽을거리를 골라요.</p>')
    if start:
        header += f'<p>비교 기간: {start} ~ {start + timedelta(days=6)} (뉴욕 시간)</p>'
    if reports:
        latest = reports[0]['cumulative']
        picks = int(latest['distinct_picks'])
        later = int(latest['prior_exact_now_in_baseline'])
        total = (f'<section class="totals"><h2>누적 비교 · {escape(reports[0]["date"])} 기준</h2>'
                 f'<dl><dt>편집 검토 성공</dt><dd>{int(latest["successful_days"])}일</dd>'
                 f'<dt>추가 추천</dt><dd>{picks}건</dd><dt>이후 기존 피드에서도 같은 링크 확인</dt><dd>{later}건</dd></dl>'
                 '<p>같은 이야기라도 링크가 다르면 누적 집계에서 중복을 놓칠 수 있어요.</p></section>')
        body = total + ''.join(day_section(report) for report in reports)
    elif unavailable:
        body = '<p>지금은 비교 결과를 불러올 수 없어요.</p>'
    elif start and today >= start + timedelta(days=7):
        body = '<p>비교 기간이 끝났고, 현재 볼 수 있는 보고서가 없어요.</p>'
    else:
        body = '<p>아직 정식 비교 결과가 없어요.</p>'
    body = body + preview_html if reports else preview_html + body
    return ('<!doctype html>\n<html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title} | AI 추천 뉴스</title><style>{CSS}</style></head><body>'
            f'{header}{body}</main></body></html>\n')


def fetch_report(repo, name, event_filter):
    run = subprocess.check_output([
        'gh', 'api', '--method', 'GET', f'repos/{repo}/actions/artifacts', '-f', f'name={name}',
        '--jq', '[.artifacts[] | select((.expired | not) and .workflow_run.head_branch == "main"'
        ' and .workflow_run.head_repository_id == .workflow_run.repository_id)]'
        ' | max_by(.created_at) | .workflow_run.id // empty',
    ], text=True).strip()
    if not run:
        return None
    workflow = subprocess.check_output([
        'gh', 'api', f'repos/{repo}/actions/runs/{run}', '--jq', f'select({event_filter}) | .path',
    ], text=True).strip()
    if workflow != '.github/workflows/social-trial.yml':
        raise ValueError(f'Unexpected workflow for {name}')
    with TemporaryDirectory() as tmp:
        subprocess.run(['gh', 'run', 'download', run, '--repo', repo, '--name', name, '--dir', tmp], check=True)
        return json.loads((Path(tmp) / 'report.json').read_text(encoding='utf-8'))


def fetch_reports(repo, start, today):
    reports = []
    if start is None or start > today:
        return reports
    for offset in range(min(6, (today - start).days), -1, -1):
        day = start + timedelta(days=offset)
        name = f'monid-trial-report-{day}'
        report = fetch_report(repo, name, '.event == "schedule" or .event == "workflow_dispatch"')
        if report is None:
            continue
        if report['date'] != str(day):
            raise ValueError(f'Date mismatch in {name}')
        reports.append(report)
    return reports


REPORT_ERRORS = (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError)


def prepare_page(repo, start_value, today):
    preview_html = ''
    try:
        result = fetch_report(repo, 'monid-preview-report', '.event == "workflow_dispatch"')
        if result and date.fromisoformat(result['date']) <= today:
            preview_html = day_section(result, preview=True)
    except REPORT_ERRORS as error:
        print(f'::warning::Social preview unavailable ({type(error).__name__})', file=sys.stderr)
    start = None
    try:
        start = date.fromisoformat(start_value) if start_value else None
        return page(fetch_reports(repo, start, today), start, today, preview_html=preview_html)
    except REPORT_ERRORS as error:
        print(f'::warning::Social comparison unavailable ({type(error).__name__})', file=sys.stderr)
        return page([], start, today, unavailable=True, preview_html=preview_html)


def publish(public, comparison):
    index = public / 'index.html'
    news = index.read_text(encoding='utf-8')
    if SOCIAL_NAV not in news:
        if NEWS_NAV not in news:
            raise ValueError('Could not find the news navigation')
        index.write_text(news.replace(NEWS_NAV, SOCIAL_NAV, 1), encoding='utf-8')
    (public / 'social.html').write_text(comparison, encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('public', type=Path)
    args = parser.parse_args()
    comparison = prepare_page(os.environ['GITHUB_REPOSITORY'], os.environ.get('TRIAL_START'), datetime.now(TRIAL_TZ).date())
    publish(args.public, comparison)


if __name__ == '__main__':
    main()
