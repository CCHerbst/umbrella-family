# CleanCut Studio

Web app, AI Content Guide & Language Detection engine, and standard **MovieContentFilter 1.1.0 (`.mcf`)** API for **CleanCut** inside **Umbrella Family** on Kodi.

## Features
- **AI Parental Content Guides (5-column table):** Evidence-grounded staged pipeline (`Identifying title → Gathering evidence → Analyzing scenes & language → Checking results → Ready`) with 19 closed categories (13 visual/thematic + 6 language), 4-level intensity rubric, honest timing statuses (`verified`, `approximate`, `unknown`, `conflicting`), and explicit visual + dialogue coverage notes.
- **Hybrid Language Detection & Classification:** Deterministic configurable lexicons + contextual disambiguation (via **TypeSafe AI Jev** on OpenRouter or LLM/heuristic fallback) across `Profanity`, `Vulgar Language`, `Religious Disrespect` (separating sincere prayer/discussion from irreverent usage), `Sexual Language`, `Slurs` (never reproduced verbatim), and `Verbal Abuse`.
- **Subtitle Dialogue Anchoring:** Auto-fetches public time-aligned SRT subtitles (or accepts uploaded verified transcripts) to anchor visual scenes, detect censored captions, and generate exact per-occurrence mute cues.
- **Human Revisions Preserved:** Manual timestamp/classification corrections persist across AI regenerations.
- **Age-Group Filter Publishing & Kodi Integration:** Publish canonical guides into age-group `.mcf` versions with a fail-safe timing gate (never auto-skips on `unknown` or unapproved `approximate` timings).
- **Light / Dark / Auto Theme Selector:** Persisted in `localStorage` with high-contrast accessible badges in both themes.
- **Zero-dependency Python 3 + SQLite:** Fast Railway deploys with persistent `/data` volume.

## Environment Variables (Railway)
- `OPENROUTER_API_KEY` — OpenRouter API key for structured scene extraction, online parental guide search, and optional **TypeSafe AI Jev** (`typesafe/jev-latest`) classification & audit.
- `TMDB_API_KEY` *(optional, free tier)* — Authoritative movie/episode runtime, release year, and episode title resolution (falls back to IMDb autocomplete when unset).
- `OPENROUTER_MODEL` *(optional, default `google/gemini-2.5-flash`)*
- `OPENROUTER_SEARCH_MODEL` *(optional, default `perplexity/sonar`)*
- `OPENROUTER_JEV_MODEL` *(optional, default `typesafe/jev-latest`)*
- `DATA_DIR` *(default `/data`)*

## Run Locally
```sh
python3 filter-studio/app.py --port 8080
# Open http://127.0.0.1:8080
```

## REST API
- `GET /health` & `GET /api/config`
- `GET /api/resolve-title?q=Titanic&type=movie&year=1997`
- `POST /api/guides/generate`, `GET /api/jobs/<id>`, `POST /api/jobs/<id>/cancel`
- `GET /api/guides`, `GET /api/guides/<id>`, `DELETE /api/guides/<id>`
- `PUT /api/guides/<id>/events/<event_id>` — persist human revisions
- `GET /api/guides/<id>.csv` & `GET /api/guides/<id>.md`
- `POST /api/guides/<id>/publish-filter` — create Kodi-ready `.mcf` age-group version
- `GET /api/filters`, `POST/PUT/DELETE /api/filters/<id>`, `GET /api/filters/<id>.(mcf|edl|skp)`, `POST /api/parse-table`
