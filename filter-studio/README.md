# Umbrella Family Filter Studio

Web app & API for creating, pasting, saving, and managing custom skip/mute filter files in standard **MovieContentFilter 1.1.0 (`.mcf`)** format (with `.edl` and `.skp` downloads), designed to pair directly with **Umbrella Family** on Kodi.

## Features
- **Standard `.mcf` format** (plus `.edl` and `.skp` exports): carries IMDb ID, exact TV season/episode, edition notes, categories (`nudity`, `sex`, `violence`, `language`, `drugs`, `fear`, `other`), severity (`low`, `medium`, `high`), action (`Skip` or `Mute`), and per-scene descriptions.
- **1-Click Table Paste:** paste Markdown tables (including `00:09:45–00:11:30` and `01:24–01:29` hour:minute ranges), Google Sheets/Excel TSV, or plain lines to populate scenes automatically.
- **IMDb Title Lookup:** search titles directly in the editor to fill in exact `tt...` IMDb IDs.
- **Zero-dependency Python 3 + SQLite:** fast startup, small Docker image, persistent across deploys with a Railway Volume.
- **MVP no-auth mode:** ready to deploy immediately and prove end-to-end with Kodi before adding user accounts later.

## Run Locally
```sh
python3 filter-studio/app.py --port 8080
# Open http://127.0.0.1:8080
```

## Deploy to Railway
1. Create a new Railway project → **Deploy from GitHub repo** → select `CCHerbst/umbrella-family` (branch `feature/family-filters`), and set **Root Directory** to `filter-studio` — *or* run `cd filter-studio && railway up` from the Railway CLI.
2. In Railway **Settings → Networking**, click **Generate Domain** to get your `https://<your-app>.up.railway.app` URL.
3. *(Recommended)* In Railway **Volumes**, mount a persistent volume at `/data` (already configured as `DATA_DIR=/data`) so saved filter sheets survive redeploys.
4. In Kodi, open **Umbrella Family → Settings → Playback → Family Filters (beta)** and paste your Railway URL into **Custom Filter Studio server URL**.

## REST API (used by Umbrella Family)
- `GET /health` — server health and filter count
- `GET /api/filters?imdb=tt0120338&type=movie` (or `&type=episode&season=1&episode=2`) — list matching saved filters
- `GET /api/filters/<id>.mcf` — standard `WEBVTT MovieContentFilter 1.1.0` file (also `.edl` and `.skp`)
- `POST /api/filters`, `PUT /api/filters/<id>`, `DELETE /api/filters/<id>` — create, edit, delete filter sheets
- `POST /api/parse-table` — parse pasted Markdown/TSV scene tables into structured rows
