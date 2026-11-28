#!/usr/bin/env python3
"""Umbrella Family Filter Studio — zero-dependency web app & MCF API for Railway.

Run locally:
    python3 filter-studio/app.py
Deploy to Railway:
    Point Railway to the `filter-studio` directory (uses Dockerfile + railway.json).
    Attach a Railway Volume mounted at `/data` so saved filters persist across redeploys.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from formats import export_edl, export_mcf, export_skp, parse_pasted_table
from store import FilterStore

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
STATIC_DIR = APP_DIR / 'static'


def imdb_suggest(query):
    """Convenience IMDb ID lookup via IMDb's public autocomplete JSON."""
    cleaned = re.sub(r'[^a-zA-Z0-9 ]+', ' ', str(query or '')).strip().lower()
    if len(cleaned) < 2:
        return []
    first = cleaned[0]
    url = 'https://v3.sg.media-imdb.com/suggestion/%s/%s.json' % (first, quote(cleaned[:60]))
    req = Request(url, headers={'User-Agent': 'UmbrellaFamilyFilterStudio/1.0'})
    with urlopen(req, timeout=4.0) as resp:
        data = json.loads(resp.read(262144).decode('utf-8', 'ignore'))
    out = []
    for row in (data.get('d') or [])[:10]:
        rid = str(row.get('id') or '')
        if not re.fullmatch(r'tt\d{7,10}', rid):
            continue
        qid = str(row.get('qid') or '').lower()
        media_type = 'episode' if ('tv' in qid and 'movie' not in qid) else 'movie'
        out.append({
            'imdb': rid,
            'title': str(row.get('l') or '')[:140],
            'year': row.get('y'),
            'kind': qid or 'title',
            'media_type': media_type,
        })
    return out


def make_handler(store):
    index_html = (STATIC_DIR / 'index.html').read_bytes()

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
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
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
            if length <= 0 or length > MAX_BODY_BYTES:
                raise ValueError('Request body must be between 1 byte and 1 MiB')
            raw = self.rfile.read(length)
            return json.loads(raw.decode('utf-8'))

        def do_OPTIONS(self):
            self._send(204, b'', 'text/plain')

        def do_GET(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ('/', '/index.html'):
                self._send(200, index_html, 'text/html; charset=utf-8')
                return
            if path == '/health':
                self._send_json(200, {
                    'ok': True,
                    'service': 'umbrella-family-filter-studio',
                    'format': 'mcf-1.1.0',
                    'count': store.count(),
                })
                return
            if path == '/api/imdb-search':
                q = (qs.get('q') or [''])[0]
                try:
                    self._send_json(200, {'results': imdb_suggest(q)})
                except Exception:
                    self._send_json(200, {'results': []})
                return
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
            m_item = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})', path)
            if not m_item:
                self._send_json(404, {'error': 'Not found'})
                return
            try:
                payload = self._read_json()
            except ValueError as exc:
                self._send_json(400, {'error': str(exc)})
                return
            except Exception:
                self._send_json(400, {'error': 'Invalid JSON body'})
                return
            try:
                updated = store.update(m_item.group(1), payload)
            except ValueError as exc:
                self._send_json(422, {'error': str(exc)})
                return
            if not updated:
                self._send_json(404, {'error': 'Filter not found'})
                return
            self._send_json(200, updated)

        def do_DELETE(self):
            path = urlsplit(self.path).path
            m_item = re.fullmatch(r'/api/filters/([a-zA-Z0-9_-]{4,64})', path)
            if not m_item:
                self._send_json(404, {'error': 'Not found'})
                return
            if not store.delete(m_item.group(1)):
                self._send_json(404, {'error': 'Filter not found'})
                return
            self._send_json(200, {'deleted': True, 'id': m_item.group(1)})

    return StudioHandler


def create_server(host='0.0.0.0', port=8080, db_path=None, seed_starter=True):
    data_dir = Path(os.environ.get('DATA_DIR', str(APP_DIR / 'data')))
    db = Path(db_path) if db_path else (data_dir / 'filters.db')
    store = FilterStore(db, seed_starter=seed_starter)
    return ThreadingHTTPServer((host, int(port)), make_handler(store)), store


def main():
    parser = argparse.ArgumentParser(description='Umbrella Family Filter Studio web server')
    parser.add_argument('--host', default=os.environ.get('HOST', '0.0.0.0'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '8080')))
    parser.add_argument('--db', default=None, help='Path to SQLite database file')
    args = parser.parse_args()
    server, store = create_server(args.host, args.port, db_path=args.db)
    sys.stderr.write('Umbrella Family Filter Studio listening on http://%s:%d (db=%s, sheets=%d)\n' % (
        args.host, args.port, store.db_path, store.count()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
