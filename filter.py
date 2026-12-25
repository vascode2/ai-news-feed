"""AI-filtered news digest.

Every run (4x/day):   collect new items -> stage 1 (cheap model) scores them -> score >= CAND_MIN go to candidates.
Once a day (>= 06:00 America/New_York, first run after that):
                      stage 2 (strong model) reviews up to 120 pending candidates -> picks up to PICKS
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
import feedback
import social_editor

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
MAX_STAGE2_PER_DIGEST = 120
KEEP_DIGEST_DAYS = 7
MAX_SUMMARIES_PER_RUN = int(os.environ.get("MAX_SUMMARIES", "80"))
SITE_URL = os.environ.get("SITE_URL") or (
    "https://{0}.github.io/{1}/".format(*os.environ["GITHUB_REPOSITORY"].split("/"))
    if "/" in os.environ.get("GITHUB_REPOSITORY", "") else "https://vascode2.github.io/ai-news-feed/")
FEEDBACK_URL = os.environ.get("FEEDBACK_URL", "").rstrip("/")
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
               "content": (e.get("content") or [{}])[0].get("value"),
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
        yield {"link": e.get("link") or "", "title": e.get("title"), "summary": e.get("description"),
               "content": e.get("content"), "ts": ts, "thumb": None, "discuss": None}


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
            if not link or is_youtube(link):
                continue
            iid = hashlib.sha1((e.get("key") or link).encode()).hexdigest()[:16]
            if iid in seen:
                continue
            if NOW - e["ts"] > MAX_AGE_H * 3600:
                seen[iid] = NOW
                continue
            item = {"id": iid, "source": name, "title": clean(e["title"], 200),
                    "summary": clean(e["summary"], 4000), "link": link, "ts": e["ts"]}
            if e.get("content") and len(clean(e["content"], 100000)) > len(item["summary"]) + 200:
                item["content"] = e["content"][:60000]
            for k in ("thumb", "discuss"):
                if e.get(k):
                    item[k] = e[k]
            out.append(item)
        print(f"[feed] {name}: {len(entries)} entries")
    return out


# ---------------------------------------------------------------- links
def is_youtube(url):
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain)
               for domain in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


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


def ask_json(stage, prompt, key, check, tier=None):
    """Try providers in order; return (parsed_json, 'provider·model'). Raises ProviderError if all fail.
    tier: 0 = cheap model, 1 = strong model (default: cheap for stage1, strong otherwise)."""
    if tier is None:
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
                bad_json = "bad JSON" in str(e)
                note = "invalid editorial output" if stage == "social" else str(e)[:160]
                USAGE.append((stage, p, model, False, round(time.time() - t0, 1), None, note))
                errors.append(f"{p}#{attempt}: {note}")
                print(f"[{stage}] {p} attempt {attempt} failed: {note}", file=sys.stderr)
                if not bad_json:
                    break  # only malformed output is worth an immediate retry on the same provider
    raise ProviderError("all providers failed: " + " | ".join(errors)[:600])


# ---------------------------------------------------------------- stages
def valid_stage1_items(items, expected_ids):
    if not isinstance(items, list) or not items:
        return False
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] not in expected_ids:
            return False
        score = item.get("score")
        if type(score) is not int or not 0 <= score <= 10:
            return False
    return True


def stage1(new, profile, seen, cands):
    instr = ('\n\nYou are a news filter. For every item return JSON only: {"items":[{"id":"...","score":0-10,'
             '"title_ko":"Korean title (translate if not Korean, else copy)","why":"한국어 한 줄"}]}. '
             'Return every id exactly once. Do not use tools.\n\nITEMS:\n')
    kept = done = 0
    for k in range(0, min(len(new), MAX_STAGE1_PER_RUN), BATCH):
        batch = new[k:k + BATCH]
        slim = [{"id": i["id"], "source": i["source"], "publisher": feedback.publisher(i["link"]),
                 "title": i["title"], "summary": i["summary"][:300]} for i in batch]
        expected_ids = {i["id"] for i in batch}
        try:
            obj, by = ask_json("stage1", profile + instr + json.dumps(slim, ensure_ascii=False), "items",
                               lambda v: valid_stage1_items(v, expected_ids))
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
            s = r["score"]
            if s >= CAND_MIN:
                cands[it["id"]] = {**it, "score": s, "title_ko": r.get("title_ko") or it["title"],
                                   "why": r.get("why", ""), "stage1_by": by}
                kept += 1
    print(f"[stage1] scored {done}, new candidates {kept}, pending {len(cands)}")


def stage2(cands, profile):
    items = list(cands.values())
    slim = [{"id": c["id"], "source": c["source"], "publisher": feedback.publisher(c["link"]),
             "title": c["title"], "summary": c["summary"][:300],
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


# ---------------------------------------------------------------- articles
ART = os.path.join(DATA, "articles")  # cached article bodies, written once per pick


def sanitize(h, base):
    h = re.sub(r"(?is)<(script|style|iframe|object|embed|form|noscript)\b[^>]*>.*?</\1\s*>", "", h)
    h = re.sub(r"(?is)</?(html|head|body|meta|link|script|iframe|object|embed|form|input|button)\b[^>]*>", "", h)
    h = re.sub(r"""(?is)\s(on\w+|style|srcset)\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", "", h)

    def fix(m):
        v = html.unescape(m.group(3)).strip()
        if re.match(r"(?i)(javascript|data|vbscript):", v):
            v = "#"
        return f'{m.group(1)}="{html.escape(urllib.parse.urljoin(base, v), quote=True)}"'
    h = re.sub(r"""(?is)\b(href|src)\s*=\s*(["'])(.*?)\2""", fix, h)
    return re.sub(r"(?i)<a ", '<a target="_blank" rel="noopener" ', h).strip()


def plain(h):
    return clean(re.sub(r"(?i)<(br|/p|/h\d|/li)\b[^>]*>", "\n", h or ""), 200000)


def fetch_article(item):
    """Full article body as safe HTML + how it was obtained: full / feed / post / summary."""
    link, esc = item["link"], html.escape
    if urllib.parse.urlsplit(link).netloc.endswith("reddit.com"):  # self post: text came from the archive
        return f"<p>{esc(item['summary'])}</p>", "post"
    try:
        import trafilatura
        req = urllib.request.Request(link, headers={"User-Agent": BROWSER_UA, "Accept-Language": "ko,en;q=0.8"})
        raw = urllib.request.urlopen(req, timeout=25).read(5_000_000)
        body = trafilatura.extract(raw, url=link, output_format="html", include_links=True,
                                   include_images=True, favor_precision=True)
        if body and len(plain(body)) >= 400:
            return sanitize(body, link)[:150000], "full"
    except Exception as e:  # noqa: BLE001 - paywalls / bot blocks fall back below
        print(f"[article] {link[:90]}: {str(e)[:120]}", file=sys.stderr)
    if item.get("content"):
        return sanitize(item["content"], link)[:150000], "feed"
    return f"<p>{esc(item['summary'])}</p>", "summary"


def article(item):
    p = os.path.join(ART, item["id"] + ".html")
    return open(p, encoding="utf-8").read() if os.path.exists(p) else ""


def enrich(digests):
    """Cache each pick's full article, then give it a 2-3 sentence Korean summary written from that text."""
    os.makedirs(ART, exist_ok=True)
    picks = [i for d in sorted(digests, reverse=True) for i in digests[d]["picks"]]
    for i in picks:
        if i.get("content_kind") == "social":
            continue
        if not os.path.exists(os.path.join(ART, i["id"] + ".html")) or i.get("article_of") != i["link"] \
                or i.get("content_kind") == "summary":  # blocked last time: retry
            body, i["content_kind"] = fetch_article(i)
            i["article_of"] = i["link"]
            open(os.path.join(ART, i["id"] + ".html"), "w", encoding="utf-8").write(body)
        i.pop("content", None)
    keep = {i["id"] + ".html" for i in picks}
    for f in os.listdir(ART):
        if f not in keep:
            os.remove(os.path.join(ART, f))

    todo = [i for i in picks if not i.get("summary_ko")][:MAX_SUMMARIES_PER_RUN]
    instr = ("Summarize each article in Korean in 2-3 sentences: what it actually says (key facts, numbers, "
             "conclusions). Plain and specific, no hype, do not start with '이 글은'. Return JSON only: "
             '{"summaries":[{"id":"...","summary_ko":"..."}]}. Return every id exactly once. Do not use tools.\n\nARTICLES:\n')
    for k in range(0, len(todo), 8):
        batch = todo[k:k + 8]
        slim = [{"id": i["id"], "title": i["title"], "text": (plain(article(i)) or i["summary"])[:3000]} for i in batch]
        try:
            obj, _ = ask_json("summary", instr + json.dumps(slim, ensure_ascii=False), "summaries",
                              lambda v: isinstance(v, list) and len(v) > 0, tier=0)
        except ProviderError as e:
            print(f"[summary] {e} — retrying next run", file=sys.stderr)
            break
        res = {r.get("id"): r.get("summary_ko") for r in obj["summaries"]}
        for i in batch:
            if res.get(i["id"]):
                i["summary_ko"] = res[i["id"]].strip()
    print(f"[summary] {sum(1 for i in picks if i.get('summary_ko'))}/{len(picks)} picks summarized")
    for day in sorted(digests, reverse=True):
        dg = digests[day]
        if dg["picks"] and not dg.get("brief") and all(i.get("summary_ko") for i in dg["picks"]):
            dg["brief"] = day_brief(dg["picks"])


BRIEF_MAX = 190  # Feeder keeps only the first 200 characters of an item's description


def fit(text, n=BRIEF_MAX):
    """Cut at the last full sentence that fits, never mid-sentence."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= n:
        return text
    ends = [m.end() for m in re.finditer(r"[.!?。](?=\s|$)", text[:n])]
    return text[:ends[-1]] if ends else ""


def day_brief(picks):
    slim = [{"title": i["title_ko"], "summary": i["summary_ko"]} for i in picks]
    instr = (f"Write ONE Korean paragraph of 2-3 complete sentences, at most {BRIEF_MAX - 30} characters in total "
             "(count spaces), that tells the reader what today's digest covers: name the 3-4 most important stories "
             'concretely. No greeting, no bullet points, no ellipsis. Return JSON only: {"brief":"..."}. '
             "Do not use tools.\n\nARTICLES:\n")
    for _ in range(2):
        try:
            obj, _ = ask_json("brief", instr + json.dumps(slim, ensure_ascii=False), "brief",
                              lambda v: isinstance(v, str) and len(v) > 20, tier=0)
        except ProviderError as e:
            print(f"[brief] {e}", file=sys.stderr)
            return ""
        text = fit(obj["brief"])
        if text:
            return text
    return ""


# ---------------------------------------------------------------- output
def short_url(url, n=60):
    u = urllib.parse.urlsplit(url)
    s = u.netloc.removeprefix("www.") + u.path.rstrip("/")
    return s if len(s) <= n else s[:n - 1] + "…"


def discuss_label(url):
    host = urllib.parse.urlsplit(url).netloc
    return {"news.hada.io": "GeekNews 토론", "news.ycombinator.com": "HN 토론"}.get(
        host, "Reddit 토론" if host.endswith("reddit.com") else "토론")


CSS = ("body{font:16px/1.65 system-ui,-apple-system,sans-serif;max-width:46rem;margin:auto;padding:16px;color:#222}"
       "a{color:#1a5fd0}h1{font-size:1.5rem}h2{font-size:1rem;color:#888;margin:28px 0 10px}"
       ".card{position:relative;display:block;padding:14px 16px;margin:0 0 12px;border:1px solid #e3e3e8;border-radius:10px;"
       "color:inherit;text-decoration:none}.card:hover{border-color:#1a5fd0}"
       ".card-main{display:block;color:inherit;text-decoration:none}"
       ".card h3{margin:0 0 6px;font-size:1.08rem;line-height:1.4}.card p{margin:0;color:#444}"
       ".feedback-more{display:inline-grid;place-items:center;flex:none;width:2.75rem;height:2.75rem;"
       "border-radius:8px;color:inherit;font-size:1.4rem;line-height:1;text-decoration:none}"
       ".feedback-more:hover{background:#eef3fc}"
       ".card>.feedback-more{position:absolute;inset-block-start:8px;inset-inline-end:10px}"
       ".card:has(>.feedback-more) h3{padding-inline-end:3rem;min-block-size:2.375rem}"
       ".article-title{display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin:16px 0}"
       ".article-title h1{margin:0;min-width:0;overflow-wrap:anywhere}"
       "[data-feedback-item][hidden]{display:none}"
       ".feedback-hidden:not([hidden]){position:fixed;z-index:2;inset:auto 16px max(12px,env(safe-area-inset-bottom));"
       "width:fit-content;display:flex;align-items:center;gap:12px;padding:8px 12px;margin:auto;"
       "border:1px solid #9caab8;border-radius:8px;background:#fff;color:#222}"
       ".feedback-hidden button{font:inherit;color:inherit;background:transparent;border:0;text-decoration:underline;cursor:pointer}"
       ".feedback-sheet{position:fixed;inset:auto 0 0;margin:0 auto max(8px,env(safe-area-inset-bottom));"
       "box-sizing:border-box;width:min(36rem,calc(100% - 16px));max-width:none;max-height:82dvh;overflow:auto;"
       "padding:16px 18px;border:1px solid #dce3ea;border-radius:16px;background:#fff;color:#222}"
       ".feedback-sheet::backdrop{background:#0c14296b}"
       ".feedback-sheet header{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px}"
       ".feedback-sheet h2{font-size:1.13rem;color:inherit;margin:0}"
       ".feedback-sheet button{font:inherit;cursor:pointer;border:1px solid #9caab8;border-radius:8px;"
       "padding:8px 12px;color:inherit;background:transparent}"
       ".feedback-direction:not([hidden]){display:grid;grid-template-columns:1fr 1fr;gap:10px}"
       ".feedback-direction button{display:grid;place-items:center;min-height:3.5rem;"
       "font-size:1.9rem;line-height:1;font-weight:600}"
       ".feedback-direction button:hover{background:#eef3fc}"
       ".feedback-sheet iframe{display:block;width:100%;height:17rem;max-height:62dvh;border:0}"
       ".meta{font-size:.82rem;color:#888;margin-top:6px}"
       ".orig{display:block;padding:12px 14px;margin:0 0 18px;background:#eef3fc;border-radius:10px;"
       "font-weight:600;word-break:break-all}.sum{padding:12px 14px;border-left:3px solid #1a5fd0;"
       "background:#f6f6f8;margin:0 0 20px}article img{max-width:100%;height:auto}"
       "article pre{overflow:auto;background:#f4f4f6;padding:10px}article p pre{display:inline;padding:1px 4px}article table{display:block;overflow:auto}"
       ".note{color:#888;font-size:.9rem}"
       "@media(prefers-color-scheme:dark){body{background:#151517;color:#ddd}a{color:#8ab4ff}"
       ".card{border-color:#333}.card p{color:#bbb}.orig{background:#1f2a3d}.sum{background:#1e1e22}"
       ".feedback-more:hover{background:#272b34}"
       ".feedback-direction button:hover{background:#303745}"
       ".feedback-sheet,.feedback-hidden:not([hidden]){background:#20242b;color:#e2e7ee;border-color:#4a5260}"
       "article pre{background:#1e1e22}}")

FEEDBACK_SHEET = ('<dialog id="feedback-menu" class="feedback-sheet" aria-labelledby="feedback-heading">'
                  '<header><h2 id="feedback-heading">기사 피드백</h2><form method="dialog">'
                  '<button aria-label="피드백 메뉴 닫기">닫기</button></form></header>'
                  '<div class="feedback-direction" hidden>'
                  '<button type="button" data-direction="up" aria-label="이런 기사 더 보기" '
                  'title="이런 기사 더 보기"><span aria-hidden="true">👍</span></button>'
                  '<button type="button" data-direction="down" aria-label="이런 기사 덜 보기" '
                  'title="이런 기사 덜 보기"><span aria-hidden="true">👎</span></button></div>'
                  '<p class="feedback-hidden-note" role="status" hidden>기사를 숨겼어요.</p>'
                  '<div class="feedback-picker"></div></dialog>'
                  '<div id="feedback-hidden" class="feedback-hidden" hidden>'
                  '<span role="status">기사를 숨겼어요.</span><button type="button">다시 표시</button></div>')


def page_html(title, body, asset_prefix=""):
    script = (f'<script defer src="{asset_prefix}feedback-menu.js?v=3" '
              f'data-feedback-base="{html.escape(FEEDBACK_URL)}"></script>') if FEEDBACK_URL else ""
    return ("<!doctype html><html lang=ko><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><title>{title}</title><style>{CSS}</style>"
            f"{script}{body}{FEEDBACK_SHEET if FEEDBACK_URL else ''}")
KIND_NOTE = {"summary": "원문 사이트가 자동 수집을 막아 본문을 가져오지 못했습니다. 위 링크에서 원문을 읽어 주세요.",
             "feed": "원문 사이트가 자동 수집을 막아 RSS에 포함된 본문을 표시합니다."}


def overview(i):
    return i.get("summary_ko") or i.get("why") or clean(i["summary"], 220)


def feedback_menu_link(item, rss=False):
    if not FEEDBACK_URL:
        return ""
    query = urllib.parse.urlencode({"id": item["id"]})
    url = html.escape(f"{FEEDBACK_URL}/vote?{query}")
    attrs = "" if rss else ' class="feedback-more" aria-controls="feedback-menu" aria-haspopup="dialog"'
    return f'<a href="{url}" aria-label="기사 피드백 더보기"{attrs}>⋯</a>'


def write_outputs(digests):
    os.makedirs(PUB, exist_ok=True)
    for sub in ("a", "d"):
        shutil.rmtree(os.path.join(PUB, sub), ignore_errors=True)
        os.makedirs(os.path.join(PUB, sub))
    esc = html.escape
    rss = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>',
           f"<title>AI 추천 뉴스</title><link>{esc(SITE_URL)}</link>",
           "<description>매일 아침 6시, AI가 고른 AI·테크 읽을거리</description>",
           f"<lastBuildDate>{format_datetime(datetime.now(timezone.utc))}</lastBuildDate>"]
    sections, feedback_articles = [], {}
    for day in sorted(digests, reverse=True):
        dg = digests[day]
        if not dg["picks"]:
            continue
        cards, feed_cards = [], []
        for rank, i in enumerate(dg["picks"], 1):
            link, page = esc(i["link"]), f"a/{i['id']}.html"
            discuss = (f" · <a href=\"{esc(i['discuss'])}\" target=_blank rel=noopener>{discuss_label(i['discuss'])}</a>"
                       if i.get("discuss") else "")
            top = (f"<a class=orig href=\"{link}\" target=_blank rel=noopener>🔗 원문 보기 · {esc(short_url(i['link']))}</a>")
            kind = i.get("content_kind")
            note = KIND_NOTE.get(kind)
            body = ""
            if kind != "social":
                content = article(i) or f"<p>{esc(i['summary'])}</p>"
                body = f"<article>{content}</article><hr>{top}"
            orig_title = f"<p class=meta>{esc(i['title'])}</p>" if i["title"] != i["title_ko"] else ""
            menu = feedback_menu_link(i)
            article_id = esc(i["id"])
            detail = (f"<p><a href=../index.html>← 목록</a></p>"
                      f'<section class="feedback-article" data-feedback-item="{article_id}">{top}'
                      f"<div class=article-title><h1>{esc(i['title_ko'])}</h1>{menu}</div>{orig_title}"
                      f"<p class=meta>{esc(i['source'])} · {day}{discuss}</p>"
                      f"<div class=sum>{esc(overview(i))}</div>"
                      + (f"<p class=note>{note}</p>" if note else "") +
                      f"{body}</section>")
            open(os.path.join(PUB, page), "w", encoding="utf-8").write(
                page_html(esc(i["title_ko"]), detail, asset_prefix="../"))
            cards.append(f'<div class=card data-feedback-item="{article_id}"><a class=card-main href="{page}"><h3>{esc(i["title_ko"])}</h3>'
                         f"<p>{esc(overview(i))}</p><div class=meta>{esc(i['source'])}</div></a>"
                         f"{menu}</div>")
            # RSS readers (Feeder) ignore CSS: plain heading / paragraph / divider blocks render as cards
            url = esc(SITE_URL + page)
            feed_cards.append(f"<h3><a href=\"{url}\">{rank}. {esc(i['title_ko'])}</a> {feedback_menu_link(i, rss=True)}</h3>"
                              f"<p>{esc(overview(i))}</p>"
                              f"<p><small>{esc(i['source'])} · <a href=\"{url}\">전체 기사 보기 →</a></small></p><hr>")
            if FEEDBACK_URL:
                feedback_articles[i["id"]] = {"title": i["title_ko"][:200], "summary": overview(i)[:180],
                                               "source": i["source"][:80], "publisher": feedback.publisher(i["link"])[:100]}
        sections.append(f"<h2>{day}</h2>{''.join(cards)}")
        dpage = f"d/{day}.html"
        open(os.path.join(PUB, dpage), "w", encoding="utf-8").write(page_html(
            f"{day} AI 추천 뉴스", f"<p><a href=../index.html>← 전체</a></p><h1>{day} AI 추천 뉴스</h1>"
            + "".join(cards).replace('href="a/', 'href="../a/'), asset_prefix="../"))
        # list preview in readers: a complete paragraph that fits Feeder's 200-char snippet, no thumbnail
        preview = dg.get("brief") or ""
        if not preview:
            for i in dg["picks"]:
                nxt = f"{preview} · {i['title_ko']}" if preview else i["title_ko"]
                if len(nxt) > BRIEF_MAX:
                    break
                preview = nxt
        # Feeder's list preview = first 200 chars of the body flattened to one line. Start the body with the
        # brief and pad it to exactly 200 UTF-16 units with no-break spaces (kept by Feeder's converter, shown
        # as blanks) so the cards' text never leaks into the preview and nothing is cut with "…".
        pad = max(0, 200 - 1 - len(preview.encode("utf-16-le")) // 2)
        intro = f"<p>{esc(preview)}</p><p>{'&#160;' * pad}</p><hr>" if preview else ""
        rss.append(f"<item><title>{day} AI 추천 뉴스 · {len(dg['picks'])}건</title>"
                   f"<link>{esc(SITE_URL + dpage)}</link><guid isPermaLink=\"false\">digest-{day}</guid>"
                   f"<pubDate>{format_datetime(datetime.fromtimestamp(dg['ts'], timezone.utc))}</pubDate>"
                   f"<description>{esc(preview)}</description>"
                   f"<content:encoded>{esc(intro + ''.join(feed_cards))}</content:encoded></item>")
    rss.append("</channel></rss>")
    open(os.path.join(PUB, "feed.xml"), "w", encoding="utf-8").write("\n".join(rss))
    open(os.path.join(PUB, "index.html"), "w", encoding="utf-8").write(page_html(
        "AI 추천 뉴스", f"<h1>AI 추천 뉴스</h1><p class=meta><a href=feed.xml>RSS</a></p>{''.join(sections)}"))
    if FEEDBACK_URL:
        with open(os.path.join(PUB, "feedback-articles.json"), "w", encoding="utf-8") as f:
            json.dump(feedback_articles, f, ensure_ascii=False, separators=(",", ":"))


def resolve_picks(picks):
    resolved = [item if item.get("content_kind") == "social" else resolve(item)
                for item in picks if not is_youtube(item["link"])]
    return [item for item in resolved if not is_youtube(item["link"])]


def social_posts(path):
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as file:
            sample = json.load(file)
        posts = sample["posts"]
        if not isinstance(posts, list):
            raise ValueError("Invalid social sample")
        print("[social] source requests:", sample["sources"])
        return posts
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        print("[social] sample could not be read; continuing with ordinary news", file=sys.stderr)
        return []


def social_picks(posts, digests, todays_news, public_profile, vote_context, votes, key):
    if not posts:
        return []
    blockers = list(todays_news)
    blockers.extend(item for day in sorted(digests, reverse=True) for item in digests[day]["picks"])

    def private_editor(prompt, _ids):
        try:
            result, _ = ask_json("social", prompt + vote_context, "picks", lambda value: isinstance(value, list), tier=0)
            return result
        except ProviderError:
            return None

    return social_editor.pick_posts(posts, blockers, public_profile, private_editor, key, feedback.social_priority(votes))


def main():
    # The editor CLIs must not inherit the Monid credential.
    monid_key = os.environ.pop("MONID_API_KEY", None)
    with open(os.path.join(ROOT, "profile.md"), encoding="utf-8") as file:
        public_profile = file.read()
    votes = feedback.recent_votes(FEEDBACK_URL, os.environ.get("FEEDBACK_READ_TOKEN"))
    vote_context = feedback.selection_profile(votes)
    profile = public_profile + vote_context
    seen = load("seen.json", {})
    cands = load("candidates.json", {})
    cands = {key: item for key, item in cands.items() if not is_youtube(item["link"])}
    digests = load("digests.json", {})

    published_social = [item for digest in digests.values() for item in digest["picks"]
                        if item.get("content_kind") == "social"]
    social_links = set().union(*(social_editor.url_keys(item) for item in published_social))
    if social_links:
        cands = {key: item for key, item in cands.items() if not social_editor.url_keys(item) & social_links}
    new = sorted(collect(seen), key=lambda x: -x["ts"])
    if social_links:
        new = [item for item in new if not social_editor.url_keys(item) & social_links]
    print(f"[run] new items: {len(new)}; providers: {[p for p in ORDER if available(p)]}")
    stage1(new, profile, seen, cands)

    cutoff = NOW - KEEP_DIGEST_DAYS * 86400
    digests = {day: digest for day, digest in digests.items() if digest["ts"] >= cutoff}
    for digest in digests.values():
        resolved = resolve_picks(digest["picks"])
        if len(resolved) != len(digest["picks"]):
            digest.pop("brief", None)
        digest["picks"] = resolved

    local = datetime.now(TZ)
    today = local.strftime("%Y-%m-%d")
    if FORCE_DIGEST or local.hour >= DIGEST_HOUR:
        edition = digests.get(today, {"ts": NOW, "picks": []})
        existing = edition["picks"]
        news_picks = []
        if cands and not edition.get("news_reviewed") and not any(item.get("content_kind") != "social" for item in existing):
            ranked = sorted(cands.items(), key=lambda entry: -entry[1]["score"])
            news_picks = resolve_picks(stage2(dict(ranked[:MAX_STAGE2_PER_DIGEST]), profile))
            if social_links:
                news_picks = [item for item in news_picks if not social_editor.url_keys(item) & social_links]
            cands = dict(ranked[MAX_STAGE2_PER_DIGEST:])
            edition["news_reviewed"] = True
            digests[today] = edition
        posts = social_posts(os.environ.get("SOCIAL_INPUT"))
        socials = social_picks(posts, digests, news_picks, public_profile, vote_context, votes, monid_key)
        if news_picks or socials:
            edition["picks"] = news_picks + existing + socials
            edition.pop("brief", None)
            digests[today] = edition
        print(f"[digest] {today}: {len(edition['picks'])} total picks, {len(socials)} new social")
    else:
        print(f"[digest] skipped (local {local:%H:%M}, done={today in digests}, pending={len(cands)})")

    enrich(digests)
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
