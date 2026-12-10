"""Fetch feeds, let an LLM (GitHub Models) score each new item against profile.md,
and publish the keepers as one RSS feed (public/feed.xml) + a simple HTML page.

Env: GITHUB_TOKEN (needs `models: read`), MODEL (default openai/gpt-4.1-mini),
     MIN_SCORE (default 7), DRY_RUN=1 to skip the LLM and accept nothing.
"""
import calendar, hashlib, html, json, os, re, subprocess, sys, time, urllib.error, urllib.request
from email.utils import format_datetime
from datetime import datetime, timezone

import feedparser

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA, PUB = os.path.join(ROOT, "data"), os.path.join(ROOT, "public")
BACKEND = os.environ.get("BACKEND", "copilot")   # copilot | openai-compatible (ENDPOINT)
MODEL = os.environ.get("MODEL", "claude-haiku-5.5")
MIN_SCORE = int(os.environ.get("MIN_SCORE", "7"))
ENDPOINT = os.environ.get("ENDPOINT", "https://models.github.ai/inference/chat/completions")
MAX_AGE_H = 72            # ignore items older than this
PER_FEED = 30             # newest N entries per feed
MAX_SCORE_PER_RUN = 240   # cap LLM work per run (keeps subscription usage low)
BATCH = int(os.environ.get("BATCH", "40"))  # items per model call; bigger = fewer premium requests
KEEP_DAYS = 5             # how long accepted items stay in the feed
NOW = time.time()
UA = "Mozilla/5.0 (compatible; ai-news-feed/1.0)"


def load(name, default):
    p = os.path.join(DATA, name)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def save(name, obj):
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def feeds():
    for line in open(os.path.join(ROOT, "feeds.txt"), encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "|" in line:
            name, url = (s.strip() for s in line.split("|", 1))
            yield name, url


def clean(s, n):
    s = re.sub(r"<[^>]+>", " ", html.unescape(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:n]


def collect(seen):
    out = []
    for name, url in feeds():
        try:
            d = feedparser.parse(url, agent=UA)
        except Exception as e:  # noqa: BLE001
            print(f"[feed] {name}: {e}", file=sys.stderr)
            continue
        for e in d.entries[:PER_FEED]:
            link = e.get("link") or ""
            if not link:
                continue
            iid = hashlib.sha1(link.encode()).hexdigest()[:16]
            if iid in seen:
                continue
            t = e.get("published_parsed") or e.get("updated_parsed")
            ts = calendar.timegm(t) if t else NOW
            if NOW - ts > MAX_AGE_H * 3600:
                seen[iid] = NOW  # too old: never look at it again
                continue
            out.append({"id": iid, "source": name, "title": clean(e.get("title"), 200),
                        "summary": clean(e.get("summary"), 400), "link": link, "ts": ts})
        print(f"[feed] {name}: {len(d.entries)} entries")
    return out


def ask(batch, profile):
    items = [{"id": i["id"], "source": i["source"], "title": i["title"], "summary": i["summary"][:300]} for i in batch]
    sys_msg = (profile + "\n\nYou are a news filter. For every item return JSON: "
               '{"items":[{"id":"...","score":0-10,"title_ko":"Korean title (translate if not Korean, else copy)",'
               '"why":"한국어 한 줄 요약 (무엇이 흥미로운지)"}]}. Return every id exactly once.')
    if BACKEND == "copilot":
        return ask_copilot(sys_msg, items)
    body = {"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": sys_msg},
                         {"role": "user", "content": json.dumps(items, ensure_ascii=False)}]}
    req = urllib.request.Request(ENDPOINT, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read().decode("utf-8", "replace")
    try:
        content = json.loads(raw)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError) as e:
        raise ServiceDown(f"unexpected response: {raw[:200]!r}") from e
    return {x["id"]: x for x in json.loads(content).get("items", []) if "id" in x}


class ServiceDown(Exception):
    """Model endpoint answered with something that is not a completion (outage)."""


def ask_copilot(sys_msg, items):
    """Score via GitHub Copilot CLI (subscription). Auth: COPILOT_GITHUB_TOKEN (fine-grained PAT, Copilot Requests)."""
    prompt = (sys_msg + "\n\nDo not use any tools. Reply with the JSON object only, no prose, no code fences.\n\nITEMS:\n"
              + json.dumps(items, ensure_ascii=False))
    cmd = ["copilot", "-p", prompt, "--model", MODEL, "--no-custom-instructions", "--stream", "off",
           "--disable-builtin-mcps", "--output-format", "json"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    out = ""  # last assistant message from the JSONL event stream (unwrapped, unlike text mode)
    for line in r.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "assistant.message" and ev.get("data", {}).get("content"):
            out = ev["data"]["content"].strip()
    m = re.search(r"\{.*\}", out, re.S)
    if r.returncode != 0 or not m:
        raise ServiceDown(f"copilot rc={r.returncode} out={out[:200]!r} err={r.stderr.strip()[:300]!r}")
    return {x["id"]: x for x in json.loads(m.group(0), strict=False).get("items", []) if "id" in x}


def score(new, profile, seen):
    kept, done = [], 0
    for k in range(0, min(len(new), MAX_SCORE_PER_RUN), BATCH):
        batch = new[k:k + BATCH]
        try:
            res = ask(batch, profile)
        except urllib.error.HTTPError as e:
            print(f"[llm] HTTP {e.code}: {e.read()[:300]!r}", file=sys.stderr)
            if e.code == 429:
                break  # rate limited: leave the rest for the next run
            continue
        except ServiceDown as e:
            print(f"[llm] {e} — stopping, items will be retried next run", file=sys.stderr)
            break
        except Exception as e:  # noqa: BLE001
            print(f"[llm] {e}", file=sys.stderr)
            continue
        for it in batch:
            r = res.get(it["id"])
            if r is None:
                continue  # not answered: retry next run
            seen[it["id"]] = NOW
            done += 1
            s = int(r.get("score", 0) or 0)
            if s >= MIN_SCORE:
                kept.append({**it, "score": s, "title_ko": r.get("title_ko") or it["title"], "why": r.get("why", "")})
        time.sleep(2)
    print(f"[llm] scored {done}, kept {len(kept)}")
    return kept


def write_outputs(items):
    os.makedirs(PUB, exist_ok=True)
    items = sorted(items, key=lambda x: x["ts"], reverse=True)[:150]
    esc = html.escape
    rss = ['<?xml version="1.0" encoding="UTF-8"?>', '<rss version="2.0"><channel>',
           "<title>AI 추천 뉴스</title><link>https://github.com/</link>",
           "<description>LLM-filtered AI / tech news</description>",
           f"<lastBuildDate>{format_datetime(datetime.now(timezone.utc))}</lastBuildDate>"]
    for i in items:
        desc = f"<p><b>{esc(i['why'])}</b> (점수 {i['score']})</p><p>{esc(i['title'])}</p><p>{esc(i['summary'])}</p>"
        rss.append(
            f"<item><title>{esc(i['title_ko'])}</title><link>{esc(i['link'])}</link>"
            f"<guid isPermaLink=\"false\">{i['id']}</guid><author>{esc(i['source'])}</author>"
            f"<category>{esc(i['source'])}</category>"
            f"<pubDate>{format_datetime(datetime.fromtimestamp(i['ts'], timezone.utc))}</pubDate>"
            f"<description>{esc(desc)}</description></item>")
    rss.append("</channel></rss>")
    open(os.path.join(PUB, "feed.xml"), "w", encoding="utf-8").write("\n".join(rss))
    rows = "".join(
        f"<li><a href=\"{esc(i['link'])}\">{esc(i['title_ko'])}</a> <small>{esc(i['source'])} · {i['score']}</small>"
        f"<br><span>{esc(i['why'])}</span></li>" for i in items)
    open(os.path.join(PUB, "index.html"), "w", encoding="utf-8").write(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>AI 추천 뉴스</title><style>body{font:16px/1.6 system-ui,sans-serif;max-width:44rem;margin:auto;padding:16px}"
        "li{margin:0 0 14px}span{color:#666}@media(prefers-color-scheme:dark){body{background:#151517;color:#ddd}a{color:#8ab4ff}span{color:#999}}</style>"
        f"<h1>AI 추천 뉴스</h1><p><a href=feed.xml>RSS</a></p><ul>{rows}</ul>")


def main():
    profile = open(os.path.join(ROOT, "profile.md"), encoding="utf-8").read()
    seen = load("seen.json", {})
    items = load("items.json", [])
    new = collect(seen)
    new.sort(key=lambda x: x["ts"], reverse=True)
    print(f"[run] new items: {len(new)}")
    if os.environ.get("DRY_RUN") != "1":
        items += score(new, profile, seen)
    items = [i for i in items if NOW - i["ts"] < KEEP_DAYS * 86400]
    seen = {k: v for k, v in seen.items() if NOW - v < 14 * 86400}
    save("seen.json", seen)
    save("items.json", items)
    write_outputs(items)
    print(f"[run] feed items: {len(items)}")


if __name__ == "__main__":
    main()
