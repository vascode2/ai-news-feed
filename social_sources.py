"""Collect a bounded, isolated sample of public social posts through Monid."""

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

API = "https://api.monid.ai/v1"
WINDOW = 86400
CAP = 40
COLLECTION_TIMEOUT = 300
RUN_TIMEOUT = 90
X_QUERIES = [
    "(\"AI coding\" OR \"coding agent\" OR \"코딩 에이전트\")",
    "(\"open source LLM\" OR \"local AI\" OR \"로컬 AI\")",
    "(\"AI workflow\" OR \"AI video\" OR \"AI 활용\")",
]
THREADS_QUERIES = ["AI coding", "AI workflow", "AI 활용"]
THREADS_CREATORS = ["qjc.ai", "steady__study.dev", "ibexdream.ai"]
THREADS_TIMELINE = ("scrapecreators", "/threads/user-posts", 0.003)
SOURCES = {
    "X": ("anyapi", "/twitter.search", 0.001),
    "Threads": ("tikhub", "/api/v1/threads/web/search_recent_v2", 0.005),
    "Reddit": ("sft", "/free/reddit/subreddit-posts", 0.0),
}
URL_RE = re.compile(r'https?://[^\s<>"\']+', re.I)


class ApiError(Exception):
    def __init__(self, code, stop=False):
        self.code, self.stop = code, stop


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())


def request(key, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(API + path, data=data, headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST" if data is not None else "GET")
    try:
        with OPENER.open(req, timeout=30) as response:
            status = response.status
            result = json.load(response)
    except HTTPError as exc:
        raise ApiError(f"HTTP {exc.code}", exc.code in (401, 402, 403)) from None
    except (OSError, HTTPException):
        raise ApiError("네트워크 오류") from None
    except ValueError:
        raise ApiError("JSON 오류") from None
    return status, result


def valid_price(inspect, cap, route=None):
    price = inspect.get("price")
    if not isinstance(price, dict) or price.get("flatFee") not in (None, 0):
        return False
    # Route matrices differ from ordinary per-call prices. Only accept an
    # unambiguous, explicitly matched per-call route entry.
    if price.get("type") == "PER_UNIT_MATRIX" and route:
        selectors = price.get("selectors")
        variants = price.get("variants")
        if not isinstance(selectors, list) or not isinstance(variants, list):
            return False
        if (len(selectors) != 1 or not isinstance(selectors[0], dict)
                or selectors[0].get("key") != "route" or selectors[0].get("in") != "body"):
            return False
        candidates = [v for v in variants if isinstance(v, dict) and v.get("when") == {"route": route}]
        if len(candidates) != 1:
            return False
        price = candidates[0].get("price")
        if not isinstance(price, dict):
            return False
    if price.get("type") != "PER_CALL" or price.get("currency", "USD") != "USD":
        return False
    amount = price.get("amount")
    if isinstance(amount, dict):
        if amount.get("currency") != "USD":
            return False
        amount = amount.get("value")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or not 0 <= amount <= cap:
        return False
    if price.get("flatFee") not in (None, 0):
        return False
    # Do not approve explicit BYOK or additional fees anywhere in the metadata.
    notes = str(inspect.get("notes", "")).lower()
    if inspect.get("byok") or re.search(r'byok|bring.your.own|requires?.{0,20}(?:api.?key|credential)', notes):
        return False
    return True


def reddit_input(schema, subreddit):
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties", schema)
    for container in ("queryParams", "body"):
        section = props.get(container, {})
        fields = section.get("properties", {}) if isinstance(section, dict) else {}
        name = next((x for x in ("subreddit", "subredditName", "subreddit_name") if x in fields), None)
        if not name or "sort" not in fields:
            continue
        sort = fields["sort"]
        if isinstance(sort, dict) and "enum" in sort and "new" not in sort["enum"]:
            continue
        args = {name: subreddit, "sort": "new"}
        if "limit" in fields:
            field = fields["limit"]
            maximum = field.get("maximum", 25) if isinstance(field, dict) else 25
            args["limit"] = min(25, maximum) if isinstance(maximum, (int, float)) and maximum > 0 else 25
        return {container: args}
    return None


def run(key, provider, endpoint, input_, cap, collection_deadline=float("inf")):
    deadline = min(time.monotonic() + RUN_TIMEOUT, collection_deadline)
    status, result = request(key, "/run", {"provider": provider, "endpoint": endpoint, "input": input_, "maxCost": cap})
    if not isinstance(result, dict):
        raise ApiError("응답 형식 오류")
    if status == 202:
        run_id = result.get("runId")
        if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', run_id):
            raise ApiError("실행 ID 오류")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 3:
                raise ApiError("실행 응답 대기 시간 초과")
            time.sleep(3)
            _, result = request(key, "/runs/" + quote(run_id, safe=""))
            if not isinstance(result, dict):
                raise ApiError("응답 형식 오류")
            if result.get("status") not in ("READY", "RUNNING"):
                break
    if result.get("status") == "BLOCKED":
        raise ApiError("Monid 실행 차단", stop=True)
    if result.get("status") != "COMPLETED":
        raise ApiError("실행 미완료")
    meta = result.get("providerResponse")
    if not isinstance(meta, dict) or not isinstance(meta.get("httpStatus"), int):
        raise ApiError("제공자 상태 누락")
    http = meta["httpStatus"]
    if not 200 <= http < 300:
        raise ApiError(f"제공자 HTTP {http}", http in (401, 402, 403))
    return result.get("output")


def rows(output):
    if isinstance(output, list):
        return output
    if isinstance(output, dict):
        for key in ("posts", "tweets", "threads", "items", "results", "children", "searchResults", "edges", "data"):
            if key in output:
                found = rows(output[key])
                if found is not None:
                    return found
    return None


def timestamp(value):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return 0.0


def public_url(value):
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        return value
    except ValueError:
        return None


def excluded(url):
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return host in ("youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com") or host.endswith(".youtube.com")


def metrics(**values):
    return {name: max(0, int(value)) for name, value in values.items()
            if type(value) in (int, float) and math.isfinite(value)}


def normalize(platform, row, now):
    if not isinstance(row, dict):
        return None
    if platform == "Reddit" and isinstance(row.get("data"), dict):
        row = row["data"]
    if platform == "Threads":
        for wrapper in ("node", "thread"):
            if isinstance(row.get(wrapper), dict):
                row = row[wrapper]
        if isinstance(row.get("thread_items"), list):
            items = row["thread_items"]
            row = items[0] if items and isinstance(items[0], dict) else {}
        if isinstance(row.get("post"), dict):
            row = row["post"]
    if row.get("retweeted_status") or row.get("retweetedStatus") or row.get("retweetedPost") or row.get("isRetweet") or row.get("crosspost_parent") or row.get("crosspost_parent_list") or row.get("reposted_post"):
        return None
    if platform == "X":
        url = public_url(row.get("url"))
        text = row.get("text")
        ts = timestamp(row.get("createdUtc"))
        engagement = metrics(likes=row.get("likeCount"), replies=row.get("replyCount"),
                             reposts=row.get("retweetCount"), views=row.get("viewCount"),
                             bookmarks=row.get("bookmarkCount"))
    elif platform == "Threads":
        code = row.get("code") or row.get("shortcode")
        url = public_url(row.get("url") or row.get("permalink"))
        if not url and isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_-]+', code):
            url = "https://www.threads.com/t/" + code
        caption = row.get("caption")
        text = caption.get("text") if isinstance(caption, dict) else caption
        ts = timestamp(row.get("taken_at"))
        info = row.get("text_post_app_info") or {}
        engagement = metrics(likes=row.get("like_count"),
                             replies=info.get("direct_reply_count") if isinstance(info, dict) else None)
    else:
        permalink = row.get("permalink") or row.get("url")
        url = public_url("https://www.reddit.com" + permalink if isinstance(permalink, str) and permalink.startswith("/") else permalink)
        text = "\n".join(x for x in (row.get("title"), row.get("selftext") or row.get("text")) if isinstance(x, str) and x)
        ts = timestamp(row.get("created_utc", row.get("createdUtc", row.get("postedAt"))))
        engagement = metrics(score=row.get("score", row.get("likes")),
                             comments=row.get("num_comments", row.get("numComments", row.get("comments"))))
    if not url or not isinstance(text, str) or not text.strip() or not math.isfinite(ts) or not now - WINDOW < ts <= now:
        return None
    if platform == "X" and re.match(r'^\s*RT\s+@', text, re.I):
        return None
    host = (urlsplit(url).hostname or "").lower()
    allowed = {"X": ("x.com", "twitter.com"), "Threads": ("threads.net", "threads.com"), "Reddit": ("reddit.com",)}[platform]
    if not any(host == h or host.endswith("." + h) for h in allowed):
        return None
    if platform == "X":
        match = re.search(r'/status/(\d+)', urlsplit(url).path)
    elif platform == "Threads":
        match = re.search(r'/(?:post|t)/([A-Za-z0-9_-]+)', urlsplit(url).path)
    else:
        match = re.search(r'/comments/([A-Za-z0-9]+)', urlsplit(url).path)
    if not match:
        return None
    ident = match.group(1)
    if platform == "X":
        url = "https://x.com/i/status/" + ident
    elif platform == "Threads":
        url = "https://www.threads.com/t/" + ident
    else:
        url = "https://www.reddit.com/comments/" + ident + "/"
    links = []
    urls = URL_RE.findall(text)
    for field in ("url", "external_url", "link") if platform == "Reddit" else ("external_url",):
        if isinstance(row.get(field), str):
            urls.append(row[field])
    entities = row.get("entities")
    if isinstance(entities, dict) and isinstance(entities.get("urls"), list):
        urls += [x.get("expanded_url") or x.get("expandedUrl") for x in entities["urls"] if isinstance(x, dict)]
    for candidate in urls:
        link = public_url(candidate.rstrip('.,!?)]}') if isinstance(candidate, str) else None)
        if link and excluded(link):
            return None
        if link and link != url and link not in links:
            links.append(link)
    return {"id": platform.lower() + ":" + ident, "platform": platform, "url": url, "ts": ts, "text": text.strip()[:4000], "links": links[:30], "engagement": engagement}


def subreddits():
    path = Path(__file__).with_name("feeds.txt")
    return [line.split("reddit:", 1)[1].strip() for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#") and "reddit:" in line][:5]


def collect(key, now, verification=False):
    sources = {p: {"ok": 0, "failed": 0} for p in SOURCES}
    by_platform = {p: {} for p in SOURCES}
    plans = [
        ("X", SOURCES["X"], X_QUERIES[:1] if verification else X_QUERIES),
        ("Threads", SOURCES["Threads"], ["AI"] if verification else THREADS_QUERIES),
        ("Threads", THREADS_TIMELINE, THREADS_CREATORS),
    ]
    if not verification:
        plans.append(("Reddit", SOURCES["Reddit"], subreddits()))
    stop = False
    deadline = time.monotonic() + COLLECTION_TIMEOUT
    for platform, source, queries in plans:
        if stop or time.monotonic() >= deadline:
            break
        unique = by_platform[platform]
        if not queries or (source == THREADS_TIMELINE and unique):
            continue
        provider, endpoint, cap = source
        try:
            _, meta = request(key, "/inspect", {"provider": provider, "endpoint": endpoint})
            if not isinstance(meta, dict) or not valid_price(meta, cap, "lynx" if platform == "X" else None):
                price = meta.get("price") if isinstance(meta, dict) else None
                keys = sorted(k for k in price if isinstance(k, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,40}', k)) if isinstance(price, dict) else []
                print(f"{platform}: 가격 객체 키 {json.dumps(keys)}", file=sys.stderr)
                raise ApiError("가격 확인 실패")
            if platform == "Reddit" and queries:
                schema = meta.get("input") or meta.get("inputSchema")
                if not reddit_input(schema, queries[0]):
                    raise ApiError("Reddit 입력 형식 확인 실패")
        except ApiError as exc:
            sources[platform]["failed"] += 1
            print(f"{platform}: {exc.code}", file=sys.stderr)
            stop = exc.stop
            continue
        for query in queries:
            if time.monotonic() >= deadline:
                sources[platform]["failed"] += 1
                print(f"{platform}: 수집 제한 시간 초과", file=sys.stderr)
                break
            if platform == "X":
                input_ = {"body": {"query": query + " within_time:1d -filter:retweets",
                                   "route": "lynx", "limit": 20, "queryType": "Top"}}
            elif source == THREADS_TIMELINE:
                input_ = {"queryParams": {"handle": query, "trim": True}}
            elif platform == "Threads":
                input_ = {"queryParams": {"query": query, "start_time": int(now - WINDOW), "end_time": int(now)}}
            else:
                input_ = reddit_input(schema, query)
            try:
                output = run(key, provider, endpoint, input_, cap, deadline)
                result_rows = rows(output)
                if result_rows is None:
                    keys = sorted(k for k in output if isinstance(k, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,40}', k)) if isinstance(output, dict) else []
                    print(f"{platform}: 결과 형식 오류; 최상위 키 {json.dumps(keys)}", file=sys.stderr)
                    raise ApiError("결과 형식 오류")
                sources[platform]["ok"] += 1
                recognized = False
                for row in result_rows:
                    candidate = normalize(platform, row, now)
                    if candidate:
                        recognized = True
                        old = unique.get(candidate["id"])
                        if old is None or sum(candidate["engagement"].values()) > sum(old["engagement"].values()):
                            unique[candidate["id"]] = candidate
                if result_rows and not recognized:
                    first = result_rows[0]
                    keys = sorted(k for k in first if isinstance(k, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,40}', k)) if isinstance(first, dict) else []
                    print(f"{platform}: 유효한 최신 게시물 없음; 항목 키 {json.dumps(keys)}", file=sys.stderr)
            except ApiError as exc:
                sources[platform]["failed"] += 1
                print(f"{platform}: {exc.code}", file=sys.stderr)
                if exc.stop:
                    stop = True
                    break
    posts = [post for unique in by_platform.values() for post in
             sorted(unique.values(), key=lambda p: (-sum(p["engagement"].values()), -p["ts"], p["id"]))[:CAP]]
    return {"collected_at": float(now), "posts": posts, "sources": sources}


def main():
    parser = argparse.ArgumentParser(description="Monid 공개 소셜 게시물 수집")
    parser.add_argument("output", help="수집 결과 JSON 경로")
    parser.add_argument("--verify", action="store_true", help="X와 Threads의 소량만 확인")
    args = parser.parse_args()
    key = os.environ.get("MONID_API_KEY")
    if not key:
        print("MONID_API_KEY가 설정되지 않았습니다.", file=sys.stderr)
        return 1
    result = collect(key, time.time(), args.verify)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
