# AGENTS.md — ai-digest

- **Назначение:** еженедельный дайджест релизов и находок по SillyTavern, локальной генерации изображений (Stability Matrix, reForge, Illustrious XL / LoRA) и локальным LLM с суммаризацией через Gemini REST API.
- **Стек:** Python 3.12, только `requests` и `python-dotenv` (без браузера и тяжёлых SDK).
- **Точка входа:** `main.py` — сбор GitHub/Reddit/RSS → фильтр по `state.json` → запрос в Gemini (ретраи 5/15/30 с) → `reports/YYYY-MM-DD.md` → Telegram (или алерт при сбое) → обновление `state.json`.
- **Конфигурация:** `config.json` (GitHub, сабреддиты, `rss_feeds`, `max_rss_items: 10`), `.env` (`GEMINI_API_KEY`, `GEMINI_MODEL`, `TG_BOT_TOKEN`, `TG_CHAT_ID`), `state.json` (до `200` ID на источник).
- **Модель по умолчанию:** `gemini-4-hydrogen` через `generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent`.
- **Источники GitHub:** `SillyTavern/SillyTavern`, `LykosAI/StabilityMatrix` (`/releases/latest`) и `reForge Commits` (`commits/main.atom` в `rss_feeds`).
- **Источники Reddit:** `r/SillyTavernAI` (top 15/нед.) и `r/LocalLLaMA` (top 10/нед.) через Arctic Shift API (`provider: arctic_shift`).
- **Ограничения парсинга:** описательный `User-Agent`, пауза `2` сек и ретраи `422` для Arctic Shift, обрезка постов до `1500` символов, до `3` топовых комментариев верхнего уровня.
- **Приоритет анализа:** отдельно отслеживать breaking changes в SillyTavern для расширения `stable-diffusion` (Image Generation), `QuickReplies` и синтаксиса `STscript`.
- **Telegram и отчёты:** разбивка сообщений по абзацам до `4096` символов с fallback на plain text при ошибках разметки; `reports/*.md` исключены в `.gitignore`.
- **Автоматизация:** `.github/workflows/digest.yml` (`workflow_dispatch` без встроенного `schedule`; запуск по Пн 12:00 `Europe/Moscow` через `cron-job.org` `#8982208`, `permissions: contents: write` для автокоммита `state.json`).

## Recent Changes
- 2026-12-01: reForge переведён на Atom (`commits/main.atom` с объединением значимых коммитов в промпте), Reddit переведён на Arctic Shift API с ретраями `422` (публичные `.rss` Reddit возвращают 404 после закрытия 2026-11-13).
- 2026-12-01: опубликован `Shaipalah/ai-digest` (Secrets: `GEMINI_API_KEY`, `TG_BOT_TOKEN` для `@shaipalah_ai_digest_bot`, `TG_CHAT_ID`), удалён встроенный `schedule` из `digest.yml`, подключён внешний запуск в `cron-job.org` (`#8982208`, Пн 12:00 MSK) и подтверждён успешный прогон.
- 2026-12-01: добавлены дедупликация через `state.json` (до 200 записей на источник, автокоммит в CI), ретраи 5/15/30 с + алерт об ошибках в Telegram, а также парсер RSS/Atom (`xml.etree.ElementTree`, `rss_feeds` и `max_rss_items` в `config.json`).
