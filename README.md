# ai-news-feed

LLM-filtered AI / tech news as one RSS feed.

- `feeds.txt` — sources
- `profile.md` — what to keep / drop (the LLM scores every new item 0–10 against this)
- `filter.py` — fetch → score with GitHub Copilot CLI (claude-haiku-5.5, subscription) → `public/feed.xml`
- Secret `COPILOT_GITHUB_TOKEN`: fine-grained PAT (user-owned) with Account permission **Copilot Requests**
- `.github/workflows/feed.yml` — runs 4×/day, publishes to GitHub Pages

Feed: `https://<owner>.github.io/ai-news-feed/feed.xml`
