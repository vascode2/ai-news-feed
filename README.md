# ai-news-feed

LLM-filtered AI / tech news, delivered as one RSS feed with a daily morning digest.

- `feeds.txt` — sources
- `profile.md` — what to keep / drop
- `filter.py`
  - every run (4×/day): stage 1, cheap model scores new items 0–10 → score ≥ 5 become candidates
  - first run after 06:00 America/New_York: stage 2, strong model picks ≤ 15 from the day's candidates → digest
  - provider fallback per stage: Copilot CLI → Claude Code CLI → Codex CLI (missing credentials are skipped)
- `.github/workflows/feed.yml` — schedule + GitHub Pages deploy

Secrets (all optional, at least one needed):
| secret | provider | how |
|---|---|---|
| `COPILOT_GITHUB_TOKEN` | Copilot (claude-haiku-5.5 / claude-opus-5.5) | fine-grained PAT, Account permission "Copilot Requests" |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude subscription (haiku / opus) | `claude setup-token` |
| `CODEX_AUTH_JSON` | ChatGPT subscription (gpt-5.6-luna / gpt-5.6-sol) | contents of `~/.codex/auth.json` |

Feed: `https://<owner>.github.io/ai-news-feed/feed.xml`
