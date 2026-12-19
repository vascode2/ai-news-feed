"""AI-filtered news digest.

Every run (4x/day):   collect new items -> stage 1 (cheap model) scores them -> score >= CAND_MIN go to candidates.
Once a day (>= 06:00 America/New_York, first run after that):
                      stage 2 (strong model) reads all pending candidates -> picks up to PICKS
                      -> written as today's digest -> public/feed.xml + index.html.

Each stage tries providers in order and falls back on any failure:
    copilot (COPILOT_GITHUB_TOKEN)  ->  claude (CLAUDE_CODE_OAUTH_TOKEN)  ->  codex (CODEX_AUTH_JSON / ~/.codex/auth.json)
A provider whose credential is missing is skipped.
"""
import calendar, hashlib, html, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from zoneinfo import ZoneInfo

import feedparser

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA, PUB = os.path.join(ROOT, "data"), os.path.join(ROOT, "public")
TZ = ZoneInfo(os.environ.get("DIGEST_TZ", "America/New_York"))
DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", "6"))
FORCE_DIGEST = os.environ.get("FORCE_DIGEST") == "1"
CAND_MIN = int(os.environ.get("CAND_MIN", "6"))      # stage-1 score to become a candidate
FALLBACK_MIN = 7                                      # used if stage 2 fails everywhere
PICKS = int(os.environ.get("PICKS", "10"))
MAX_AGE_H = 72
PER_FEED = 30
BATCH = int(os.environ.get("BATCH", "40"))
MAX_STAGE1_PER_RUN = 240
KEEP_DIGEST_DAYS = 7
NOW = time.time()
UA = "Mozilla/5.0 (compatible; ai-news-feed/1.0)"
# GeekNews answers 403 to non-browser user agents
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

MODELS = {  # provider -> (cheap, strong); "" = provider default
    "copilot": (os.environ.get("COPILOT_CHEAP", "claude-haiku-5.5"), os.environ.get("COPILOT_STRONG", "claude-opus-5.5")),
    "claude": (os.environ.get("CLAUDE_CHEAP", "haiku"), os.environ.get("CLAUDE_STRONG", "opus")),
    "codex": (os.environ.get("CODEX_CHEAP", "gpt-5.6-luna"), os.environ.get("CODEX_STRONG", "gpt-5.6-sol")),
}
ORDER = [p.strip() for p in os.environ.get("PROVIDERS", "copilot,claude,codex").split(",") if p.strip()]
USAGE = []  # (stage, provider, model, ok, seconds, credits_or_None, note)


# ---------------------------------------------------------------- storage
def load(name, default):
    p = os.path.join(DATA, name)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def save(name, obj):
    p = os.path.join(DATA, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- feeds
def feeds():
    for line in open(os.path.join(ROOT, "feeds.txt"), encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "|" in line:
            name, url = (s.strip() for s in line.split("|", 1))
            yield name, url


def clean(s, n):
    s = re.sub(r"<[^>]+>", " ", html.unescape(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:n]


def feed_entries(url):
    d = feedparser.parse(url, agent=UA)
    if not d.entries:  # some hosts (e.g. Substack) block non-browser agents from datacenter IPs
        print(f"[feed] {url}: status {d.get('status')}, retrying as a browser", file=sys.stderr)
        d = feedparser.parse(url, agent=BROWSER_UA)
    if not d.entries and d.get("status") == 403:  # IP-blocked (Substack blocks GitHub Actions): fetch via a relay
        print(f"[feed] {url}: still 403, using rss2json", file=sys.stderr)
        yield from relay_entries(url)
        return
    for e in d.entries[:PER_FEED]:
        t = e.get("published_parsed") or e.get("updated_parsed")
        comments = e.get("comments") or ""
        yield {"link": e.get("link") or "", "title": e.get("title"), "summary": e.get("summary"),
               "ts": calendar.timegm(t) if t else NOW,
               "thumb": (e.get("media_thumbnail") or [{}])[0].get("url"),
               "discuss": comments if comments.startswith("http") and comments != e.get("link") else None}


def relay_entries(url):
    q = urllib.parse.urlencode({"rss_url": url})
    req = urllib.request.Request(f"https://api.rss2json.com/v1/api.json?{q}", headers={"User-Agent": UA})
    data = json.load(urllib.request.urlopen(req, timeout=30))
    if data.get("status") != "ok":
        raise ValueError(f"rss2json: {data.get('message')}")
    for e in data.get("items", [])[:PER_FEED]:
        try:
            ts = calendar.timegm(time.strptime(e.get("pubDate", ""), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            ts = NOW
        yield {"link": e.get("link") or "", "title": e.get("title"), "summary": e.get("description") or e.get("content"),
               "ts": ts, "thumb": None, "discuss": None}


REDDIT_API = "https://arctic-shift.photon-reddit.com/api/posts/search"
REDDIT_LAG_H = 36       # the archive refreshes scores ~1-2 days after posting
REDDIT_MIN_SCORE = int(os.environ.get("REDDIT_MIN_SCORE", "20"))
REDDIT_TOP = int(os.environ.get("REDDIT_TOP", "5"))  # per subreddit per window
REDDIT_MEDIA = ("reddit.com", "redd.it")


def reddit_entries(sub):
    """Top posts of a subreddit via the Arctic Shift public archive (Reddit blocks anonymous RSS/JSON).
    Window = the 24h ending REDDIT_LAG_H ago, so scores are real; overlapping runs are deduped by `seen`."""
    end = int(NOW) - REDDIT_LAG_H * 3600
    after, rows = end - 86400, []
    for _ in range(10):
        q = urllib.parse.urlencode({"subreddit": sub, "after": after, "before": end, "limit": 100, "sort": "asc"})
        for attempt in (1, 2, 3):
            try:
                req = urllib.request.Request(f"{REDDIT_API}?{q}", headers={"User-Agent": UA, "Accept": "application/json"})
                page = json.load(urllib.request.urlopen(req, timeout=40)).get("data") or []
                break
            except Exception:  # noqa: BLE001 - the archive answers 422/429/5xx under load
                if attempt == 3:
                    raise
                time.sleep(3 * attempt)
        rows += page
        if len(page) < 100:
            break
        after = page[-1]["created_utc"]
        time.sleep(0.3)
    # automod_filtered = held for approval when archived (r/ClaudeAI holds every post); most are approved later
    rows = [r for r in rows if r.get("title") and not r.get("over_18") and not r.get("stickied")
            and r.get("removed_by_category") in (None, "automod_filtered") and (r.get("score") or 0) >= REDDIT_MIN_SCORE]
    for r in sorted(rows, key=lambda r: -r["score"])[:REDDIT_TOP]:
        permalink = "https://www.reddit.com" + r["permalink"]
        url = r.get("url") or ""
        external = url.startswith("http") and not r.get("is_self") and \
            not any(urllib.parse.urlsplit(url).netloc.endswith(h) for h in REDDIT_MEDIA)
        body = "" if re.fullmatch(r"\[(removed|deleted)\]", r.get("selftext") or "") else r.get("selftext") or ""
        yield {"link": url if external else permalink, "key": permalink, "title": r["title"],
               "summary": f"[r/{sub} ▲{r['score']} · 댓글 {r.get('num_comments', 0)}] {body}",
               "ts": r["created_utc"], "thumb": None, "discuss": permalink if external else None}


def collect(seen):
    out = []
    for name, url in feeds():
        try:
            entries = list(reddit_entries(url[7:]) if url.startswith("reddit:") else feed_entries(url))
        except Exception as e:  # noqa: BLE001
            print(f"[feed] {name}: {e}", file=sys.stderr)
            continue
        for e in entries:
            link = e["link"]
            if not link or "/shorts/" in link:
                continue
            iid = hashlib.sha1((e.get("key") or link).encode()).hexdigest()[:16]
            if iid in seen:
                continue
            if NOW - e["ts"] > MAX_AGE_H * 3600:
                seen[iid] = NOW
                continue
            item = {"id": iid, "source": name, "title": clean(e["title"], 200),
                    "summary": clean(e["summary"], 1000), "link": link, "ts": e["ts"]}
            for k in ("thumb", "discuss"):
                if e.get(k):
                    item[k] = e[k]
            out.append(item)
        print(f"[feed] {name}: {len(entries)} entries")
    return out


# ---------------------------------------------------------------- links
def strip_tracking(url):
    u = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    if not any(k.startswith("utm_") for k, _ in q):
        return url
    return urllib.parse.urlunsplit(u._replace(query=urllib.parse.urlencode([(k, v) for k, v in q if not k.startswith("utm_")])))


HADA_LIMITED = False  # GeekNews rate-limits bursts; stop for this run after a 429


def resolve(item):
    """Point the link at the original article so readers can open it / fetch its full text.
    Google News links are redirects and GeekNews blocks non-browser fetchers, so both fail in RSS readers."""
    global HADA_LIMITED
    if item.get("resolved"):
        return item
    link, extra = item["link"], {}
    host = urllib.parse.urlsplit(link).netloc
    try:
        if host == "news.google.com":
            from googlenewsdecoder import gnewsdecoder
            r = gnewsdecoder(link)
            if not r.get("decoded_url"):  # usually a transient rate limit
                time.sleep(5)
                r = gnewsdecoder(link)
            if not r.get("decoded_url"):
                raise ValueError(r.get("message") or r)
            link = r["decoded_url"]
        elif host == "news.hada.io" and "/topic" in link:
            if HADA_LIMITED:
                return item
            time.sleep(1.5)
            req = urllib.request.Request(link, headers={"User-Agent": BROWSER_UA})
            page = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
            m = re.search(r"""href=['"]([^'"]+)['"][^>]*topic-title-link""", page)
            orig = html.unescape(m.group(1)) if m else ""
            if orig.startswith("http") and "hada.io" not in orig:
                extra["discuss"] = strip_tracking(link)
                link = orig
    except Exception as e:  # noqa: BLE001 - keep the original link, retry next run
        if host == "news.hada.io" and "429" in str(e):
            HADA_LIMITED = True
        print(f"[link] could not resolve {link[:100]}: {str(e)[:160]}", file=sys.stderr)
        return item
    return {**item, "link": strip_tracking(link), "resolved": True, **extra}


# ---------------------------------------------------------------- providers
class ProviderError(Exception):
    pass


def available(p):
    if p == "copilot":
        return bool(os.environ.get("COPILOT_GITHUB_TOKEN")) and shutil.which("copilot")
    if p == "claude":
        return bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")) and shutil.which("claude")
    if p == "codex":
        if os.environ.get("CODEX_AUTH_JSON"):
            home = os.path.expanduser("~/.codex")
            os.makedirs(home, exist_ok=True)
            path = os.path.join(home, "auth.json")
            if not os.path.exists(path):
                open(path, "w").write(os.environ["CODEX_AUTH_JSON"])
                os.chmod(path, 0o600)
        return os.path.exists(os.path.expanduser("~/.codex/auth.json")) and shutil.which("codex")
    return False


def run_copilot(prompt, model):
    cmd = ["copilot", "-p", prompt, "--model", model, "--no-custom-instructions", "--stream", "off",
           "--disable-builtin-mcps", "--available-tools=", "--output-format", "json"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    text, nano = "", None
    for line in r.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "assistant.message" and ev.get("data", {}).get("content"):
            text = ev["data"]["content"]
        if ev.get("type") == "session.usage_checkpoint":
            nano = ev["data"].get("totalNanoAiu", nano)
    if r.returncode != 0 or not text:
        raise ProviderError(f"rc={r.returncode} {r.stderr.strip()[:300]}")
    return text, (nano / 1e9 if nano is not None else None)


def run_claude(prompt, model):
    cmd = ["claude", "-p", prompt, "--tools", "", "--output-format", "json", "--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    try:
        res = json.loads(r.stdout)
    except ValueError:
        raise ProviderError(f"rc={r.returncode} {(r.stdout or r.stderr).strip()[:300]}")
    if r.returncode != 0 or res.get("is_error") or not res.get("result"):
        raise ProviderError(f"rc={r.returncode} {str(res.get('result') or res)[:300]}")
    return res["result"], None


def run_codex(prompt, model):
    with tempfile.TemporaryDirectory() as tmp:
        last = os.path.join(tmp, "last.txt")
        cmd = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-o", last, "-C", tmp]
        if model:
            cmd += ["-m", model]
        r = subprocess.run(cmd + ["-"], input=prompt, capture_output=True, text=True, timeout=900)
        text = open(last, encoding="utf-8").read() if os.path.exists(last) else ""
    if r.returncode != 0 or not text.strip():
        raise ProviderError(f"rc={r.returncode} {r.stderr.strip()[-300:]}")
    return text, None


RUNNERS = {"copilot": run_copilot, "claude": run_claude, "codex": run_codex}


def ask_json(stage, prompt, key, check):
    """Try providers in order; return (parsed_json, 'provider·model'). Raises ProviderError if all fail."""
    tier = 0 if stage == "stage1" else 1
    errors = []
    for p in ORDER:
        if p not in RUNNERS or not available(p):
            continue
        model = MODELS[p][tier]
        for attempt in (1, 2):
            t0 = time.time()
            try:
                text, credits = RUNNERS[p](prompt, model)
                m = re.search(r"\{.*\}", text, re.S)
                obj = json.loads(m.group(0), strict=False) if m else None
                if not obj or not check(obj.get(key)):
                    raise ProviderError(f"bad JSON: {text[:200]!r}")
                USAGE.append((stage, p, model, True, round(time.time() - t0, 1), credits, ""))
                return obj, f"{p}·{model or 'default'}"
            except (ProviderError, subprocess.TimeoutExpired, ValueError) as e:
                USAGE.append((stage, p, model, False, round(time.time() - t0, 1), None, str(e)[:160]))
                errors.append(f"{p}#{attempt}: {e}")
                print(f"[{stage}] {p} attempt {attempt} failed: {str(e)[:200]}", file=sys.stderr)
                if "bad JSON" not in str(e):
                    break  # only malformed output is worth an immediate retry on the same provider
    raise ProviderError("all providers failed: " + " | ".join(errors)[:600])


# ---------------------------------------------------------------- stages
def stage1(new, profile, seen, cands):
    instr = ('\n\nYou are a news filter. For every item return JSON only: {"items":[{"id":"...","score":0-10,'
             '"title_ko":"Korean title (translate if not Korean, else copy)","why":"한국어 한 줄"}]}. '
             'Return every id exactly once. Do not use tools.\n\nITEMS:\n')
    kept = done = 0
    for k in range(0, min(len(new), MAX_STAGE1_PER_RUN), BATCH):
        batch = new[k:k + BATCH]
        slim = [{"id": i["id"], "source": i["source"], "title": i["title"], "summary": i["summary"][:300]} for i in batch]
        try:
            obj, by = ask_json("stage1", profile + instr + json.dumps(slim, ensure_ascii=False), "items",
                               lambda v: isinstance(v, list) and len(v) > 0)
        except ProviderError as e:
            print(f"[stage1] {e} — leaving {len(batch)} items for next run", file=sys.stderr)
            break
        res = {x.get("id"): x for x in obj["items"]}
        for it in batch:
            r = res.get(it["id"])
            if r is None:
                continue
            seen[it["id"]] = NOW
            done += 1
            s = int(r.get("score", 0) or 0)
            if s >= CAND_MIN:
                cands[it["id"]] = {**it, "score": s, "title_ko": r.get("title_ko") or it["title"],
                                   "why": r.get("why", ""), "stage1_by": by}
                kept += 1
    print(f"[stage1] scored {done}, new candidates {kept}, pending {len(cands)}")


def stage2(cands, profile):
    items = sorted(cands.values(), key=lambda x: -x["score"])[:120]
    slim = [{"id": c["id"], "source": c["source"], "title": c["title"], "summary": c["summary"][:300],
             "stage1_score": c["score"]} for c in items]
    instr = (f"\n\nYou are the final editor of this reader's morning digest. From the candidates pick at most {PICKS} "
             "that are most worth their time. Merge duplicates about the same story (keep the best source). "
             "Rank best first. Return JSON only: "
             '{"picks":[{"id":"...","title_ko":"Korean title","why":"한국어 1~2문장: 왜 이 사람에게 읽을 가치가 있는지"}]}. '
             "Do not use tools.\n\nCANDIDATES:\n")
    try:
        obj, by = ask_json("stage2", profile + instr + json.dumps(slim, ensure_ascii=False), "picks",
                           lambda v: isinstance(v, list))
        picks = []
        for p in obj["picks"][:PICKS]:
            c = cands.get(p.get("id"))
            if c:
                picks.append({**c, "title_ko": p.get("title_ko") or c["title_ko"], "why": p.get("why") or c["why"], "by": by})
        return picks
    except ProviderError as e:
        print(f"[stage2] {e} — falling back to stage-1 scores >= {FALLBACK_MIN}", file=sys.stderr)
        return [{**c, "by": c["stage1_by"] + " (1차 점수)"} for c in items if c["score"] >= FALLBACK_MIN][:PICKS]


# ---------------------------------------------------------------- output
def short_url(url, n=60):
    u = urllib.parse.urlsplit(url)
    s = u.netloc.removeprefix("www.") + u.path.rstrip("/")
    return s if len(s) <= n else s[:n - 1] + "…"


def discuss_label(url):
    host = urllib.parse.urlsplit(url).netloc
    return {"news.hada.io": "GeekNews 토론", "news.ycombinator.com": "HN 토론"}.get(
        host, "Reddit 토론" if host.endswith("reddit.com") else "토론")


def write_outputs(digests):
    os.makedirs(PUB, exist_ok=True)
    esc = html.escape
    rss = ['<?xml version="1.0" encoding="UTF-8"?>', '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>',
           "<title>AI 추천 뉴스</title><link>https://github.com/</link>",
           "<description>매일 아침 6시, AI가 고른 AI·테크 읽을거리</description>",
           f"<lastBuildDate>{format_datetime(datetime.now(timezone.utc))}</lastBuildDate>"]
    sections = []
    for day in sorted(digests, reverse=True):
        dg = digests[day]
        rows = []
        for rank, i in enumerate(dg["picks"], 1):
            pub = datetime.fromtimestamp(dg["ts"] - rank, timezone.utc)  # keeps rank order in readers
            link = esc(i["link"])
            img = f"<p><a href=\"{link}\"><img src=\"{esc(i['thumb'])}\" alt=\"\"></a></p>" if i.get("thumb") else ""
            discuss = f" · <a href=\"{esc(i['discuss'])}\">{discuss_label(i['discuss'])}</a>" if i.get("discuss") else ""
            orig = f"<a href=\"{link}\">🔗 원문: {esc(short_url(i['link']))}</a>"
            desc = (f"{img}<p>{orig}{discuss}</p><p><b>{esc(i['why'])}</b></p><p>{esc(i['source'])} · {esc(i['title'])}</p>"
                    f"<p>{esc(i['summary'])}</p><p>{orig}{discuss}</p>"
                    f"<p><small>{day} #{rank} · {esc(i['by'])}</small></p>")
            media = f"<media:thumbnail url=\"{esc(i['thumb'])}\"/>" if i.get("thumb") else ""
            rss.append(f"<item><title>{esc(i['title_ko'])}</title><link>{link}</link>"
                       f"<guid isPermaLink=\"false\">{day}-{i['id']}</guid><category>{esc(i['source'])}</category>"
                       f"<pubDate>{format_datetime(pub)}</pubDate>{media}<description>{esc(desc)}</description></item>")
            thumb = f"<a href=\"{link}\"><img src=\"{esc(i['thumb'])}\" alt=\"\"></a><br>" if i.get("thumb") else ""
            rows.append(f"<li>{thumb}<a href=\"{link}\">{esc(i['title_ko'])}</a> <small>{esc(i['source'])} · <a href=\"{link}\">{esc(short_url(i['link']))}</a>{discuss}</small>"
                        f"<br><span>{esc(i['why'])}</span></li>")
        sections.append(f"<h2>{day}</h2><ol>{''.join(rows)}</ol>")
    rss.append("</channel></rss>")
    open(os.path.join(PUB, "feed.xml"), "w", encoding="utf-8").write("\n".join(rss))
    open(os.path.join(PUB, "index.html"), "w", encoding="utf-8").write(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>AI 추천 뉴스</title><style>body{font:16px/1.6 system-ui,sans-serif;max-width:44rem;margin:auto;padding:16px}"
        "li{margin:0 0 14px}span{color:#666}img{max-width:320px;width:100%;border-radius:6px}@media(prefers-color-scheme:dark){body{background:#151517;color:#ddd}"
        "a{color:#8ab4ff}span{color:#999}}</style>"
        f"<h1>AI 추천 뉴스</h1><p><a href=feed.xml>RSS</a></p>{''.join(sections)}")


def main():
    profile = open(os.path.join(ROOT, "profile.md"), encoding="utf-8").read()
    seen = load("seen.json", {})
    cands = load("candidates.json", {})
    digests = load("digests.json", {})

    new = sorted(collect(seen), key=lambda x: -x["ts"])
    print(f"[run] new items: {len(new)}; providers: {[p for p in ORDER if available(p)]}")
    stage1(new, profile, seen, cands)

    local = datetime.now(TZ)
    today = local.strftime("%Y-%m-%d")
    if (FORCE_DIGEST or local.hour >= DIGEST_HOUR) and today not in digests and cands:
        picks = stage2(cands, profile)
        digests[today] = {"ts": NOW, "picks": picks}
        cands = {}  # everything pending was reviewed
        print(f"[digest] {today}: {len(picks)} picks")
    else:
        print(f"[digest] skipped (local {local:%H:%M}, done={today in digests}, pending={len(cands)})")

    cutoff = NOW - KEEP_DIGEST_DAYS * 86400
    digests = {d: v for d, v in digests.items() if v["ts"] >= cutoff}
    for dg in digests.values():
        dg["picks"] = [resolve(i) for i in dg["picks"]]
    cands = {k: v for k, v in cands.items() if NOW - v["ts"] < 4 * 86400}
    seen = {k: v for k, v in seen.items() if NOW - v < 14 * 86400}
    save("seen.json", seen)
    save("candidates.json", cands)
    save("digests.json", digests)
    write_outputs(digests)

    print("[usage] stage | provider | model | ok | sec | credits | note")
    for u in USAGE:
        print("[usage]", " | ".join("" if x is None else str(x) for x in u))
    creds = sum(u[5] for u in USAGE if u[5])
    print(f"[usage] copilot credits this run: {creds:.2f} (≈ ${creds * 0.01:.3f})")


if __name__ == "__main__":
    main()
