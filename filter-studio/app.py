#!/usr/bin/env python3
"""Umbrella Family Filter Studio — zero-dependency web app, AI Content Guide
pipeline (OpenRouter + TypeSafe AI Jev + TMDB/IMDb + SRT Language Detector),
and MovieContentFilter 1.1.0 API for Railway.

Run locally:
    python3 filter-studio/app.py
Deploy to Railway:
    Point Railway to `filter-studio`, mount Volume at `/data`, and set:
      - OPENROUTER_API_KEY (required for AI guide generation + Jev + web search)
      - TMDB_API_KEY       (optional free key for exact runtimes & episode metadata)
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlsplit

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from ai_pipeline import (
    DEFAULT_JEV_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    DEFAULT_SEARCH_MODEL,
    GuideJobManager,
    apply_human_revisions_to_guide,
)
from evidence import discover_editions, fetch_public_subtitle, imdb_autocomplete, resolve_media_identity, search_titles
from formats import export_edl, export_mcf, export_skp, parse_pasted_table
from language_detector import build_anchor_srt, parse_subtitle_cues
from guide_schema import (
    ALL_CATEGORIES,
    CONFIG_PRESETS,
    INTENSITIES,
    INTENSITY_LABELS,
    LANGUAGE_CATEGORIES,
    RUBRIC_VERSION,
    SCHEMA_VERSION,
    VISUAL_CATEGORIES,
    config_to_filter_sheet_payload,
    export_guide_csv,
    export_guide_markdown,
    guide_to_filter_sheet_payload,
)
from store import FilterStore

MAX_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB (allows attaching full movie SRT/VTT transcripts)
STATIC_DIR = APP_DIR / 'static'


def imdb_suggest(query):
    """Backwards-compatible IMDb ID autocomplete helper."""
    hits = imdb_autocomplete(query)
    return [
        {
            'imdb': h['imdb'],
            'title': h['title'],
            'year': h.get('releaseYear'),
            'kind': h.get('kind', 'title'),
            'media_type': h.get('type', 'movie'),
        }
        for h in hits
    ]


def make_handler(
    store,
    job_manager=None,
    tmdb_api_key=None,
    llm_provider=None,
    jev_provider=None,
    subtitle_fetcher=None,
    web_search_fn=None,
):
    index_html = (STATIC_DIR / 'index.html').read_bytes()
    static_assets = {}
    for asset_name, mime in (
        ('logo.png', 'image/png'),
        ('logo-light.png', 'image/png'),
        ('logo-dark.png', 'image/png'),
        ('favicon-32.png', 'image/png'),
        ('apple-touch-icon.png', 'image/png'),
        ('favicon.ico', 'image/x-icon'),
    ):
        asset_path = STATIC_DIR / asset_name
        if asset_path.is_file():
            static_assets['/' + asset_name] = (asset_path.read_bytes(), mime)
    jobs = job_manager or GuideJobManager(store)

    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write('[filter-studio] %s %s\n' % (self.command, self.path.split('?', 1)[0]))

        def _send(self, code, body, content_type, extra_headers=None):
            if isinstance(body, str):
                body = body.encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, PUT, DELETE, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-OpenRouter-Key, X-TMDB-Key, X-SubDL-Key, X-OpenSubtitles-Key')
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code, data):
            self._send(code, json.dumps(data), 'application/json; charset=utf-8')

        def _read_json(self):
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise ValueError('Invalid Content-Length')
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError('Request body must be <= 4 MiB')
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode('utf-8'))

        def _effective_tmdb_key(self):
            hdr = (self.headers.get('X-TMDB-Key') or '').strip()
            return hdr or tmdb_api_key or os.environ.get('TMDB_API_KEY') or None

        def _effective_openrouter_key(self):
            hdr = (self.headers.get('X-OpenRouter-Key') or '').strip()
            return hdr or os.environ.get('OPENROUTER_API_KEY') or None

        def _effective_subdl_key(self):
            hdr = (self.headers.get('X-SubDL-Key') or '').strip()
            return hdr or os.environ.get('SUBDL_API_KEY') or None

        def _effective_opensubtitles_key(self):
            hdr = (self.headers.get('X-OpenSubtitles-Key') or '').strip()
            return hdr or os.environ.get('OPENSUBTITLES_API_KEY') or None

        def do_OPTIONS(self):
            self._send(204, b'', 'text/plain')

        def do_GET(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ('/', '/index.html'):
                self._send(200, index_html, 'text/html; charset=utf-8')
                return

            if path in static_assets:
                body, mime = static_assets[path]
                self._send(200, body, mime, {'Cache-Control': 'public, max-age=86400'})
                return

            if path == '/health':
                self._send_json(200, {
                    'ok': True,
                    'service': 'cleancut-studio',
                    'format': 'mcf-1.1.0',
                    'schemaVersion': SCHEMA_VERSION,
                    'rubricVersion': RUBRIC_VERSION,
                    'count': store.count(),
                    'guideCount': store.guide_count(),
                })
                return

            if path == '/api/config':
                self._send_json(200, {
                    'openrouterConfigured': bool(os.environ.get('OPENROUTER_API_KEY') or llm_provider),
                    'tmdbConfigured': bool(tmdb_api_key or os.environ.get('TMDB_API_KEY')),
                    'subdlConfigured': bool(os.environ.get('SUBDL_API_KEY')),
                    'opensubtitlesConfigured': bool(os.environ.get('OPENSUBTITLES_API_KEY')),
                    'defaultModel': DEFAULT_OPENROUTER_MODEL,
                    'searchModel': DEFAULT_SEARCH_MODEL,
                    'jevModel': DEFAULT_JEV_MODEL,
                    'schemaVersion': SCHEMA_VERSION,
                    'rubricVersion': RUBRIC_VERSION,
                    'visualCategories': [{'id': c[0], 'label': c[1], 'meaning': c[2]} for c in VISUAL_CATEGORIES],
                    'languageCategories': [{'id': c[0], 'label': c[1], 'meaning': c[2]} for c in LANGUAGE_CATEGORIES],
                    'categories': [{'id': c[0], 'label': c[1], 'meaning': c[2]} for c in ALL_CATEGORIES],
                    'intensities': [{'id': i, 'label': INTENSITY_LABELS[i]} for i in INTENSITIES],
                })
                return

            if path == '/api/imdb-search':
                q = (qs.get('q') or [''])[0]
                try:
                    self._send_json(200, {'results': imdb_suggest(q)})
                except Exception:
                    self._send_json(200, {'results': []})
                return

            if path == '/api/title-suggest':
                q = (qs.get('q') or [''])[0]
                try:
                    self._send_json(200, {'results': search_titles(q, api_key=self._effective_tmdb_key())})
                except Exception:
                    self._send_json(200, {'results': []})
                return

            if path == '/api/resolve-title':
                req_obj = {
                    'title': (qs.get('q') or qs.get('title') or [''])[0],
                    'mediaType': (qs.get('type') or ['movie'])[0],
                    'releaseYear': (qs.get('year') or [None])[0],
                    'mediaId': (qs.get('imdb') or [None])[0],
                    'tmdbId': (qs.get('tmdbId') or [None])[0],
                    'seasonNumber': (qs.get('season') or [None])[0],
                    'episodeNumber': (qs.get('episode') or [None])[0],
                    'edition': (qs.get('edition') or [None])[0],
                }
                try:
                    res = resolve_media_identity(req_obj, tmdb_api_key=self._effective_tmdb_key())
                    if res.get('status') == 'resolved' and res.get('media'):
                        m = res['media']
                        try:
                            res['detectedEditions'] = discover_editions(
                                m.get('imdb'),
                                media_type=m.get('type') or 'movie',
                                tmdb_notes=res.get('releaseNotes') or [],
                                runtime_seconds=m.get('runtimeSeconds'),
                                subdl_api_key=self._effective_subdl_key(),
                                opensubtitles_api_key=self._effective_opensubtitles_key(),
                            )
                        except Exception:
                            res['detectedEditions'] = []
                    self._send_json(200, res)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                except Exception:
                    self._send_json(502, {'error': 'Title resolution service temporarily unavailable'})
                return

            # --- Content Guides API ---
            if path == '/api/guides':
                imdb = (qs.get('imdb') or [None])[0]
                media_type = (qs.get('type') or [None])[0]
                query = (qs.get('q') or [None])[0]
                items = store.list_guides(imdb=imdb, media_type=media_type, query=query)
                self._send_json(200, {'guides': items, 'count': len(items)})
                return

            m_job = re.fullmatch(r'/api/jobs/([a-zA-Z0-9_-]{4,64})', path)
            if m_job:
                job = store.get_job(m_job.group(1))
                if not job:
                    self._send_json(404, {'error': 'Job not found'})
                    return
                out = {'job': job}
                if job.get('guideId') and job['status'] in ('ready', 'partial'):
                    out['guide'] = store.get_guide(job['guideId'])
                self._send_json(200, out)
                return

            m_guide_exp = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})\.(csv|md)', path)
            if m_guide_exp:
                gid, ext = m_guide_exp.group(1), m_guide_exp.group(2)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                cfg_id = (qs.get('config') or [None])[0]
                cfg_obj = store.get_config(gid, cfg_id, guide=guide) if cfg_id else None
                slug = re.sub(r'[^a-zA-Z0-9._-]+', '_', guide['media']['title']).strip('_') or gid
                if cfg_obj:
                    cfg_slug = re.sub(r'[^a-zA-Z0-9._-]+', '_', cfg_obj['name']).strip('_')
                    if cfg_slug:
                        slug = '%s_%s' % (slug, cfg_slug)
                if ext == 'csv':
                    content = export_guide_csv(guide, config=cfg_obj)
                    mime = 'text/csv; charset=utf-8'
                else:
                    content = export_guide_markdown(guide, config=cfg_obj)
                    mime = 'text/markdown; charset=utf-8'
                self._send(200, content, mime, {
                    'Content-Disposition': 'attachment; filename="%s_content_guide.%s"' % (slug, ext),
                })
                return

            m_cfgs = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/configs', path)
            if m_cfgs:
                gid = m_cfgs.group(1)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                self._send_json(200, {
                    'configs': guide.get('configs') or [],
                    'presets': list(CONFIG_PRESETS.values()),
                })
                return

            m_guide = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})', path)
            if m_guide:
                guide = store.get_guide(m_guide.group(1))
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                self._send_json(200, guide)
                return

            # --- Existing Filter Sheets API (Kodi .mcf / .edl / .skp) ---
            if path == '/api/filters':
                imdb = (qs.get('imdb') or [None])[0]
                media_type = (qs.get('type') or [None])[0]
                query = (qs.get('q') or [None])[0]
                season = (qs.get('season') or [None])[0]
                episode = (qs.get('episode') or [None])[0]
                try:
                    s_int = int(season) if season is not None and season != '' else None
                    e_int = int(episode) if episode is not None and episode != '' else None
                except ValueError:
                    self._send_json(400, {'error': 'Invalid season or episode parameter'})
                    return
                items = store.list_sheets(imdb=imdb, media_type=media_type, season=s_int, episode=e_int, query=query)
                self._send_json(200, {'filters': items, 'count': len(items)})
                return

            m_anchors = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})/anchors', path)
            if m_anchors:
                sheet_id = m_anchors.group(1)
                sheet = store.get(sheet_id)
                if not sheet:
                    self._send_json(404, {'error': 'Filter not found'})
                    return
                anchor_srt = store.get_sheet_anchors(sheet_id).strip()
                if not anchor_srt:
                    anchor_srt = store.find_guide_anchors(
                        sheet['imdb'],
                        media_type=sheet['media_type'],
                        season=sheet.get('season'),
                        episode=sheet.get('episode'),
                    ).strip()
                    if anchor_srt:
                        store.set_sheet_anchors(sheet_id, anchor_srt)
                if not anchor_srt:
                    is_guide_sheet = 'Published from AI Content Guide' in str(sheet.get('notes') or '')
                    allow_fetch = is_guide_sheet or (qs.get('autofetch') or ['0'])[0] == '1'
                    if allow_fetch:
                        try:
                            if subtitle_fetcher is not None:
                                fetched = subtitle_fetcher(
                                    sheet['imdb'],
                                    media_type=sheet['media_type'],
                                    season=sheet.get('season'),
                                    episode=sheet.get('episode'),
                                    language='en',
                                )
                            else:
                                fetched = fetch_public_subtitle(
                                    sheet['imdb'],
                                    media_type=sheet['media_type'],
                                    season=sheet.get('season'),
                                    episode=sheet.get('episode'),
                                    edition=sheet.get('edition'),
                                    subdl_api_key=self._effective_subdl_key(),
                                    opensubtitles_api_key=self._effective_opensubtitles_key(),
                                )
                            if fetched and fetched.get('text'):
                                parsed = parse_subtitle_cues(fetched['text'])
                                anchor_srt = build_anchor_srt(parsed.get('cues') or []).strip()
                                if anchor_srt:
                                    store.set_sheet_anchors(sheet_id, anchor_srt)
                        except Exception:
                            anchor_srt = ''
                if not anchor_srt:
                    self._send_json(404, {'error': 'No dialogue timing anchors available for this filter'})
                    return
                self._send(200, anchor_srt + '\n', 'text/plain; charset=utf-8')
                return

            m_export = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})\.(mcf|edl|skp)', path)
            if m_export:
                sheet_id, ext = m_export.group(1), m_export.group(2)
                sheet = store.get(sheet_id)
                if not sheet:
                    self._send_json(404, {'error': 'Filter not found'})
                    return
                try:
                    exporter = {'mcf': export_mcf, 'edl': export_edl, 'skp': export_skp}[ext]
                    content = exporter(sheet)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                    return
                slug = re.sub(r'[^a-zA-Z0-9._-]+', '_', sheet['title']).strip('_') or sheet['imdb']
                if sheet['media_type'] == 'episode' and sheet['season'] is not None and sheet['episode'] is not None:
                    slug = '%s_S%02dE%02d' % (slug, sheet['season'], sheet['episode'])
                filename = '%s_%s.%s' % (slug, sheet['imdb'], ext)
                mime = 'text/vtt; charset=utf-8' if ext == 'mcf' else 'text/plain; charset=utf-8'
                self._send(200, content, mime, {
                    'Content-Disposition': 'inline; filename="%s"' % filename,
                })
                return

            m_item = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})', path)
            if m_item:
                sheet = store.get(m_item.group(1))
                if not sheet:
                    self._send_json(404, {'error': 'Filter not found'})
                    return
                self._send_json(200, sheet)
                return

            self._send_json(404, {'error': 'Not found'})

        def do_POST(self):
            path = urlsplit(self.path).path
            try:
                payload = self._read_json()
            except ValueError as exc:
                self._send_json(400, {'error': str(exc)})
                return
            except Exception:
                self._send_json(400, {'error': 'Invalid JSON body'})
                return

            if path == '/api/guides/generate':
                if not isinstance(payload, dict):
                    self._send_json(400, {'error': 'JSON object required'})
                    return
                req = dict(payload)
                or_key = self._effective_openrouter_key()
                if or_key:
                    req['_openrouterApiKey'] = or_key
                subdl_key = self._effective_subdl_key()
                if subdl_key:
                    req['_subdlApiKey'] = subdl_key
                os_key = self._effective_opensubtitles_key()
                if os_key:
                    req['_opensubtitlesApiKey'] = os_key
                try:
                    submitted = jobs.submit(
                        req,
                        tmdb_api_key=self._effective_tmdb_key(),
                        llm_provider=llm_provider,
                        jev_provider=jev_provider,
                        subtitle_fetcher=subtitle_fetcher,
                        web_search_fn=web_search_fn,
                    )
                    code = 200 if submitted.get('cached') else 202
                    self._send_json(code, submitted)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            m_cancel = re.fullmatch(r'/api/jobs/([a-zA-Z0-9_-]{4,64})/cancel', path)
            if m_cancel:
                ok = jobs.cancel(m_cancel.group(1))
                self._send_json(200, {'cancelled': ok, 'id': m_cancel.group(1)})
                return

            m_cfg_create = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/configs', path)
            if m_cfg_create:
                gid = m_cfg_create.group(1)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                try:
                    created_cfg = store.create_config(
                        gid,
                        name=payload.get('name'),
                        preset=payload.get('preset') or 'custom',
                        rules=payload.get('rules'),
                        overrides=payload.get('overrides'),
                        duplicate_from=payload.get('duplicateFromConfigId'),
                    )
                    updated_guide = store.get_guide(gid)
                    self._send_json(201, {
                        'config': store.get_config(gid, created_cfg['id'], guide=updated_guide),
                        'guide': updated_guide,
                    })
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            m_cfg_pub = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/configs/([a-zA-Z0-9_-]{4,64})/publish', path)
            if m_cfg_pub:
                gid, cid = m_cfg_pub.group(1), m_cfg_pub.group(2)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                cfg = store.get_config(gid, cid, guide=guide)
                if not cfg:
                    self._send_json(404, {'error': 'Configuration not found'})
                    return
                try:
                    sheet_payload = config_to_filter_sheet_payload(guide, cfg, options=payload)
                    existing_sheet_id = cfg.get('publishedSheetId')
                    updated_existing = False
                    if existing_sheet_id and store.get(existing_sheet_id):
                        sheet = store.update(existing_sheet_id, sheet_payload)
                        updated_existing = True
                    else:
                        same = store.find_matching_sheet(
                            sheet_payload.get('imdb'),
                            media_type=sheet_payload.get('media_type'),
                            version_label=sheet_payload.get('version_label'),
                            season=sheet_payload.get('season'),
                            episode=sheet_payload.get('episode'),
                        )
                        if same:
                            sheet = store.update(same['id'], sheet_payload)
                            updated_existing = True
                        else:
                            sheet = store.create(sheet_payload)
                    store.mark_config_published(gid, cid, sheet['id'])
                    updated_guide = store.get_guide(gid)
                    self._send_json(200 if updated_existing else 201, {
                        'sheet': sheet,
                        'updated': updated_existing,
                        'config': store.get_config(gid, cid, guide=updated_guide),
                        'guide': updated_guide,
                    })
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            m_pub = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/publish-filter', path)
            if m_pub:
                guide = store.get_guide(m_pub.group(1))
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                try:
                    ver_label = payload.get('version_label') or payload.get('versionLabel') or 'Standard'
                    sheet_payload = guide_to_filter_sheet_payload(guide, version_label=ver_label, options=payload)
                    same = store.find_matching_sheet(
                        sheet_payload.get('imdb'),
                        media_type=sheet_payload.get('media_type'),
                        version_label=sheet_payload.get('version_label'),
                        season=sheet_payload.get('season'),
                        episode=sheet_payload.get('episode'),
                    )
                    if same:
                        saved = store.update(same['id'], sheet_payload)
                        self._send_json(200, saved)
                    else:
                        created = store.create(sheet_payload)
                        self._send_json(201, created)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            m_batch = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/events/toggle-batch', path)
            if m_batch:
                gid = m_batch.group(1)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                event_ids = payload.get('eventIds') or []
                if not isinstance(event_ids, list) or not event_ids:
                    self._send_json(400, {'error': 'eventIds list is required'})
                    return
                valid_ids = {r['id'] for r in guide.get('rows', [])}
                target_ids = [str(eid) for eid in event_ids if str(eid) in valid_ids]
                enabled_val = bool(payload.get('enabled', True))
                author = str(payload.get('author') or 'Parent')
                try:
                    store.save_revisions_batch(gid, target_ids, {'enabled': enabled_val}, author=author)
                    updated = apply_human_revisions_to_guide(guide, store.list_revisions(gid))
                    saved = store.save_guide(guide.get('cacheKey') or gid, updated)
                    self._send_json(200, saved)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            if path == '/api/parse-table':
                try:
                    mode = str(payload.get('two_part_mode') or 'auto')
                    result = parse_pasted_table(payload.get('text') or '', two_part_mode=mode)
                    self._send_json(200, result)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            if path == '/api/filters':
                try:
                    created = store.create(payload)
                    self._send_json(201, created)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            self._send_json(404, {'error': 'Not found'})

        def do_PUT(self):
            path = urlsplit(self.path).path
            try:
                payload = self._read_json()
            except ValueError as exc:
                self._send_json(400, {'error': str(exc)})
                return
            except Exception:
                self._send_json(400, {'error': 'Invalid JSON body'})
                return

            # Viewer Configuration update (rename, rules, single or batch row toggle)
            m_cfg_put = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/configs/([a-zA-Z0-9_-]{4,64})', path)
            if m_cfg_put:
                gid, cid = m_cfg_put.group(1), m_cfg_put.group(2)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                overrides_patch = {}
                if 'eventId' in payload and 'enabled' in payload:
                    overrides_patch[str(payload['eventId'])] = bool(payload['enabled'])
                if isinstance(payload.get('eventIds'), list) and 'enabled' in payload:
                    for eid in payload['eventIds']:
                        overrides_patch[str(eid)] = bool(payload['enabled'])
                if isinstance(payload.get('overrides'), dict):
                    overrides_patch.update(payload['overrides'])
                try:
                    updated_cfg = store.update_config(
                        gid,
                        cid,
                        name=payload.get('name'),
                        rules=payload.get('rules'),
                        overrides_patch=overrides_patch or None,
                        reset_overrides=bool(payload.get('resetOverrides', False)),
                    )
                    if not updated_cfg:
                        self._send_json(404, {'error': 'Configuration not found'})
                        return
                    updated_guide = store.get_guide(gid)
                    self._send_json(200, {
                        'config': store.get_config(gid, cid, guide=updated_guide),
                        'guide': updated_guide,
                    })
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            # Human revision endpoint (persists corrections across AI regenerations!)
            m_rev = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/events/([a-zA-Z0-9._-]{2,64})', path)
            if m_rev:
                gid, eid = m_rev.group(1), m_rev.group(2)
                guide = store.get_guide(gid)
                if not guide:
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                deleted = bool(payload.get('deleted', False))
                author = str(payload.get('author') or 'Parent')
                patch = {k: v for k, v in payload.items() if k not in ('deleted', 'author')}
                try:
                    store.save_revision(gid, eid, patch, deleted=deleted, author=author)
                    updated = apply_human_revisions_to_guide(guide, store.list_revisions(gid))
                    saved = store.save_guide(guide.get('cacheKey') or gid, updated)
                    self._send_json(200, saved)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                return

            m_item = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})', path)
            if m_item:
                try:
                    updated = store.update(m_item.group(1), payload)
                except ValueError as exc:
                    self._send_json(422, {'error': str(exc)})
                    return
                if not updated:
                    self._send_json(404, {'error': 'Filter not found'})
                    return
                self._send_json(200, updated)
                return

            self._send_json(404, {'error': 'Not found'})

        def do_DELETE(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            m_cfg_del = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})/configs/([a-zA-Z0-9_-]{4,64})', path)
            if m_cfg_del:
                gid, cid = m_cfg_del.group(1), m_cfg_del.group(2)
                del_sheet = str(qs.get('delete_sheet', ['0'])[0]).lower() in ('1', 'true', 'yes')
                if not store.delete_config(gid, cid, delete_sheet=del_sheet):
                    self._send_json(404, {'error': 'Configuration not found'})
                    return
                updated_guide = store.get_guide(gid)
                self._send_json(200, {'deleted': True, 'id': cid, 'guide': updated_guide})
                return

            m_guide = re.fullmatch(r'/api/guides/([a-zA-Z0-9_-]{4,64})', path)
            if m_guide:
                del_sheets = str(qs.get('delete_sheets', ['0'])[0]).lower() in ('1', 'true', 'yes')
                if not store.delete_guide(m_guide.group(1), delete_sheets=del_sheets):
                    self._send_json(404, {'error': 'Content guide not found'})
                    return
                self._send_json(200, {'deleted': True, 'id': m_guide.group(1)})
                return

            if path == '/api/filters/by-title':
                imdb = (qs.get('imdb', [''])[0] or '').strip()
                mtype = (qs.get('type', ['movie'])[0] or 'movie').strip().lower()
                season = int(qs['season'][0]) if qs.get('season') and qs['season'][0].isdigit() else None
                episode = int(qs['episode'][0]) if qs.get('episode') and qs['episode'][0].isdigit() else None
                removed = store.delete_sheets_for_title(imdb, media_type=mtype, season=season, episode=episode)
                self._send_json(200, {'deleted': True, 'count': removed})
                return

            m_item = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})', path)
            if m_item:
                if not store.delete(m_item.group(1)):
                    self._send_json(404, {'error': 'Filter not found'})
                    return
                self._send_json(200, {'deleted': True, 'id': m_item.group(1)})
                return

            self._send_json(404, {'error': 'Not found'})

    return StudioHandler


def create_server(
    host='0.0.0.0',
    port=8080,
    db_path=None,
    seed_starter=True,
    tmdb_api_key=None,
    llm_provider=None,
    jev_provider=None,
    subtitle_fetcher=None,
    web_search_fn=None,
):
    data_dir = Path(os.environ.get('DATA_DIR', str(APP_DIR / 'data')))
    db = Path(db_path) if db_path else (data_dir / 'filters.db')
    store = FilterStore(db, seed_starter=seed_starter)
    job_manager = GuideJobManager(store)
    handler = make_handler(
        store,
        job_manager=job_manager,
        tmdb_api_key=tmdb_api_key,
        llm_provider=llm_provider,
        jev_provider=jev_provider,
        subtitle_fetcher=subtitle_fetcher,
        web_search_fn=web_search_fn,
    )
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.job_manager = job_manager
    return server, store


def main():
    parser = argparse.ArgumentParser(description='CleanCut Studio web server')
    parser.add_argument('--host', default=os.environ.get('HOST', '0.0.0.0'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '8080')))
    parser.add_argument('--db', default=None, help='Path to SQLite database file')
    args = parser.parse_args()
    seed = str(os.environ.get('SEED_STARTER', '0')).strip().lower() in ('1', 'true', 'yes')
    server, store = create_server(args.host, args.port, db_path=args.db, seed_starter=seed)
    sys.stderr.write(
        'CleanCut Studio listening on http://%s:%d (db=%s, sheets=%d, guides=%d, openrouter=%s, tmdb=%s)\n'
        % (
            args.host, args.port, store.db_path, store.count(), store.guide_count(),
            'yes' if os.environ.get('OPENROUTER_API_KEY') else 'no',
            'yes' if os.environ.get('TMDB_API_KEY') else 'no',
        )
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.job_manager.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
