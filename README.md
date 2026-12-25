# ai-news-feed

LLM-filtered AI / tech news, delivered as one RSS feed with a daily morning digest.

- `feeds.txt` — sources: news / newsletter RSS (incl. SemiAnalysis, Clouded Judgement, WSJ Tech) and `reddit:<subreddit>` lines. Items whose original link is on YouTube are excluded.
  - Reddit blocks anonymous RSS/JSON, so `reddit:` lines use the free Arctic Shift archive: the 24h window ending 36h ago (scores are real by then), top `REDDIT_TOP` (5) posts with score ≥ `REDDIT_MIN_SCORE` (20)
  - X has no free read access; AI chatter from X/Reddit is also covered by Latent Space's AINews recap
- `profile.md` — what to keep / drop
- `filter.py`
  - every run (4×/day): stage 1, cheap model scores new items 0–10 → score ≥ 6 become candidates
  - first run at or after 06:00 America/New_York: stage 2, strong model picks ≤ 10 from up to 120 pending candidates. Overflow stays pending until reviewed or until its four-day retention expires.
  - provider fallback per stage: Copilot CLI → Claude Code CLI → Codex CLI (missing credentials are skipped)
- picked links are resolved to the original article (Google News redirects decoded, GeekNews → original URL) so RSS readers can open / fetch the full article; every item shows a visible `🔗 원문` link plus a GeekNews / HN / Reddit discussion link when there is one
- after each run, every pick gets its full article cached in `data/articles/<id>.html` (trafilatura; falls back to the feed's own content or the summary when a site blocks fetching) and a 2–3 sentence Korean summary (cheap model)
- RSS: one item per day; its description is a one-paragraph brief of the day (≤ 190 chars, Feeder keeps 200), no thumbnail
- output: `index.html` = one-column cards (title + summary) → `a/<id>.html` = original link at the top, summary, full article. RSS has one item per day (`d/<day>.html`) whose content is the day's cards (title + summary, plain HTML so readers like Feeder render it); each card links to the article page
- `.github/workflows/feed.yml` — schedule + GitHub Pages deploy

## Seven-day social comparison

The **Social feed trial** in GitHub Actions compares a daily sample of public X, Threads and Reddit posts from the past 24 hours with the existing digest. It reports up to three discoveries that add something the digest missed. Open **소셜 비교 결과** from the news homepage to see daily coverage, recommendations, original post links, and the running total. Existing news and RSS items stay unchanged. The comparison page only shows public links and short summaries, not the original post text.

Set the `MONID_API_KEY` Actions secret and set `MONID_TRIAL_START` to the first trial date (`YYYY-MM-DD`, New York time). The scheduled collection starts at 06:45 New York time. A manual `preview` runs all three sources and publishes a labeled preview without counting toward the trial. `verification` checks a small billable X and Threads sample and one editorial call without publishing. Each mode is bounded and never tops up Monid. The trial attempts collection at most once per day for seven calendar days. Failed or partial days are reported instead of being treated as days with nothing to read. Reports are retained for 14 days. The news workflow's `publish_only` option refreshes the website without collecting or scoring anything.

## Article feedback

When configured, the ⋯ menu beside each article title offers more or fewer articles like it. Choosing less immediately hides that article in the current browser. Signed-in readers can then add an optional reason to the recorded vote, and first-time voters can use the access code prompt. Use the menu to change or remove a vote. In Feeder, the per-feed Custom Tab opener loads this digest view directly from the article list. Recent votes guide the feed's selection stages, with source, topic, coverage quality, and repetition treated as different signals.

The feedback worker stores one private vote per article in Cloudflare D1. First-time browser access uses an access code. Votes and the selection profile assembled from them stay out of the GitHub Pages output.

Deploy `feedback-worker/wrangler.toml` with Wrangler, then apply the D1 migrations with `wrangler d1 migrations apply DB --remote --config feedback-worker/wrangler.toml`. Set three independent random Worker secrets named `VOTE_ACCESS_CODE`, `VOTE_SESSION_TOKEN`, and `FEEDBACK_READ_TOKEN`. Share the access code with the reader. Set the GitHub Actions repository variable `FEEDBACK_URL` to the deployed Worker URL and set the matching `FEEDBACK_READ_TOKEN` as a GitHub Actions secret. Run the feed workflow to publish the links and article catalogue.

Secrets (all optional, at least one needed):
| secret | provider | how |
|---|---|---|
| `COPILOT_GITHUB_TOKEN` | Copilot (claude-haiku-5.5 / claude-opus-5.5) | fine-grained PAT, Account permission "Copilot Requests" |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude subscription (haiku / opus) | `claude setup-token` |
| `CODEX_AUTH_JSON` | ChatGPT subscription (gpt-5.6-luna / gpt-5.6-sol) | contents of `~/.codex/auth.json` |

Feed: `https://<owner>.github.io/ai-news-feed/feed.xml`
