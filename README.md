# AI Digest

Автоматический еженедельный дайджест обновлений и полезных находок по **SillyTavern**, локальной генерации изображений (**Stability Matrix**, **WebUI reForge**, **Illustrious XL / LoRA**) и локальным **LLM**.

Скрипт собирает свежие релизы с GitHub и лучшие посты за неделю с Reddit, фильтрует шум и формирует структурированную сводку через **Google Gemini REST API**, сохраняя её в `reports/YYYY-MM-DD.md` и отправляя в Telegram.

## Структура проекта

- `main.py` — основной скрипт сбора, дедупликации, суммаризации, сохранения и отправки дайджеста.
- `config.json` — настройка источников (репозитории GitHub, сабреддиты, `rss_feeds`, лимиты, паузы) без правки кода.
- `state.json` — история уже обработанных элементов (теги релизов GitHub, ID постов Reddit, GUID/ссылки RSS; до 200 записей на источник).
- `.env.example` — шаблон переменных окружения.
- `requirements.txt` — зависимости (`requests`, `python-dotenv`).
- `reports/` — каталог с сохранёнными выпусками `YYYY-MM-DD.md` (игнорируется в Git).
- `.github/workflows/digest.yml` — workflow для еженедельного запуска, автокоммита `state.json` и ручного триггера в GitHub Actions.
- `AGENTS.md` — краткая памятка по проекту для AI-агентов.

## Дедупликация (`state.json`) и надёжность

- При каждом запуске скрипт сравнивает собранные релизы, посты и RSS-записи с `state.json` и отбрасывает уже обработанные.
- Если новых элементов нет ни в одном источнике, запрос к Gemini API и отправка в Telegram пропускаются.
- Файл `state.json` обновляется только после успешной генерации отчёта (и успешной отправки в Telegram, если заданы `TG_BOT_TOKEN` и `TG_CHAT_ID`). По каждому источнику сохраняются последние `200` записей.
- Сетевые запросы к источникам и Gemini API выполняют до `3` повторных попыток с паузами `5`, `15` и `30` секунд при таймаутах и кодах `429`, `500`, `502`, `503`, `504`. При окончательном сбое в Telegram отправляется короткое служебное уведомление с причиной ошибки.

## Поддержка RSS / Atom (`config.json`)

В `config.json` можно подключить любые RSS 2.0 / 1.0 или Atom-ленты без дополнительных зависимостей (парсинг через стандартный `xml.etree.ElementTree`):

```json
"rss_feeds": [
  { "name": "Example Blog", "url": "https://example.com/feed.xml" }
],
"max_rss_items": 10
```

- `rss_feeds` — список объектов с полями `name` (название источника в контексте) и `url` (ссылка на XML-ленту).
- `max_rss_items` — максимальное число последних записей, забираемых из каждой ленты за один проход (по умолчанию `10`).

## Локальный запуск (Windows / Linux / macOS)

1. Создайте виртуальное окружение и установите зависимости:

   ```powershell
   cd C:\Projects\ai-digest
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

   Для Linux/macOS активация: `source .venv/bin/activate`.

2. Создайте `.env` на основе шаблона `.env.example`:

   ```powershell
   Copy-Item .env.example .env
   ```

   Заполните переменные в `.env`:
   - `GEMINI_API_KEY` — API-ключ из Google AI Studio (обязательно).
   - `GEMINI_MODEL` — модель Gemini (по умолчанию `gemini-4-hydrogen`).
   - `TG_BOT_TOKEN` — токен Telegram-бота от `@BotFather` (опционально).
   - `TG_CHAT_ID` — ID чата, канала или пользователя (опционально).

   Если `TG_BOT_TOKEN` или `TG_CHAT_ID` не заданы, дайджест будет только сохранён в `reports/YYYY-MM-DD.md`.

3. При необходимости отредактируйте `config.json` (источники, лимиты постов, задержку между запросами к Reddit).

4. Запустите генерацию дайджеста:

   ```powershell
   python main.py
   ```

## Настройка GitHub Actions

1. Загрузите проект в приватный или публичный репозиторий на GitHub.
2. Откройте **Settings → Secrets and variables → Actions → Repository secrets** и добавьте секреты:
   - `GEMINI_API_KEY` (обязательно)
   - `GEMINI_MODEL` (опционально; если не указан, используется `gemini-4-hydrogen`)
   - `TG_BOT_TOKEN` (опционально, для отправки в Telegram)
   - `TG_CHAT_ID` (опционально, для отправки в Telegram)
3. Workflow `.github/workflows/digest.yml` запускается по `workflow_dispatch` (по расписанию каждый понедельник в **12:00 MSK** через внешний триггер `cron-job.org` без встроенного `schedule`).
4. Для ручного запуска перейдите во вкладку **Actions → Weekly AI Digest → Run workflow**. Готовый отчёт дополнительно сохраняется в артефактах запуска (`ai-digest-report`) на 30 дней.
