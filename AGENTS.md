# AGENTS.md — ai-digest

- **Purpose:** Weekly digest of SillyTavern, local image gen (Stability Matrix, reForge, Illustrious XL/LoRA), and local LLM updates summarized via Gemini REST API.
- **Stack:** Python 3.12 (`requests`, `python-dotenv` only; no browser or heavy SDKs).
- **Entrypoint:** `main.py` — collect GitHub/Reddit/RSS -> filter via `state.json` -> Gemini request (retries 5/15/30s) -> `reports/YYYY-MM-DD.md` -> Telegram (or error alert) -> update `state.json`.
- **Config & Model:** `config.json` (GitHub, subreddits, `rss_feeds`, `max_rss_items: 10`), `.env` (`GEMINI_API_KEY`, `GEMINI_MODEL`, `TG_BOT_TOKEN`, `TG_CHAT_ID`), `state.json` (max `200` IDs/source); default `gemini-4-hydrogen` at `generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent`.
- **Sources:** GitHub `SillyTavern/SillyTavern`, `LykosAI/StabilityMatrix` (`/releases/latest`), `reForge Commits` (`commits/main.atom` in `rss_feeds`); Reddit `r/SillyTavernAI` (top 15/wk), `r/LocalLLaMA` (top 10/wk) via Arctic Shift API (`provider: arctic_shift`).
- **Parsing Rules:** Descriptive `User-Agent`, `2`s delay + `422` retries on Arctic Shift, `1500`-char post limit, top `3` top-level comments; prioritize SillyTavern breaking changes in `stable-diffusion` (Image Generation), `QuickReplies`, and `STscript`.
- **Output & CI:** Split Telegram msgs by paragraph <= `4096` chars (plain-text fallback); `reports/*.md` gitignored; `.github/workflows/digest.yml` (`workflow_dispatch` only, `permissions: contents: write` for `state.json` auto-commit, triggered Mon 12:00 `Europe/Moscow` via `cron-job.org` `#8982208`).

## Recent Changes
- 2026-12-01: Switched reForge to Atom (`commits/main.atom`, grouping key commits in prompt) and Reddit to Arctic Shift API with `422` retries (public `.rss` feeds return 404 since 2026-11-13).
- 2026-12-01: Published `Shaipalah/ai-digest` (Secrets: `GEMINI_API_KEY`, `TG_BOT_TOKEN` for `@shaipalah_ai_digest_bot`, `TG_CHAT_ID`), removed built-in `schedule` from `digest.yml`, configured `cron-job.org` `#8982208` (Mon 12:00 MSK), verified run.
- 2026-12-01: Added `state.json` deduplication (max 200/source, CI auto-commit), 5/15/30s retries + Telegram error alerts, and RSS/Atom parser (`xml.etree.ElementTree`, `rss_feeds`, `max_rss_items`).
