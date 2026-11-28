# -*- coding: utf-8 -*-
"""Custom Filter Studio server provider (downloads standard MCF 1.1.0 filters).

Never sends stream URLs, headers, signed tokens, or filenames — only title IMDb
ID, media type, and exact season/episode numbers.
"""
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time
from urllib.parse import urlencode, urlsplit

from resources.lib.modules.family_filters import FilterError, MAX_BYTES, parse_mcf
from resources.lib.modules.family_filter_timing import episode_number, validate_identity


def normalize_server_url(raw_url):
    """Validate and normalize a user-configured CleanCut Studio URL."""
    url = str(raw_url or '').strip().rstrip('/')
    if not url:
        raise FilterError('Configure a CleanCut Studio server URL in Family Filters settings first')
    if re.search(r'[\x00-\x20\x7f\\]', url) or len(url) > 512:
        raise FilterError('Invalid CleanCut Studio server URL')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or
            parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise FilterError('Use an http(s) CleanCut Studio server URL without embedded credentials or query strings')
    return url


def _clean_display(value, limit=160):
    return re.sub(r'[\[\]\x00-\x1f\x7f]', '', str(value or ''))[:limit]


def _read_bounded(base_url, path, request=None, timeout=(3.5, 8.0)):
    url = normalize_server_url(base_url) + path
    session = None
    if request is None:
        from requests import Session
        session = Session()
        session.trust_env = False
        request = session.request
    response = None
    try:
        response = request('GET', url, headers={'Accept': '*/*', 'User-Agent': 'UmbrellaFamily/1.0'},
                           timeout=timeout, stream=True, allow_redirects=False)
        if response.status_code == 404:
            raise FilterError('CleanCut filter was not found on your CleanCut Studio server')
        if response.status_code != 200:
            raise FilterError('CleanCut Studio server returned HTTP %s' % response.status_code)
        length = response.headers.get('Content-Length')
        if length and (not str(length).isdigit() or int(length) > MAX_BYTES):
            raise FilterError('CleanCut filter response exceeds 2 MiB limit')
        chunks, size, started = [], 0, time.monotonic()
        for chunk in response.iter_content(chunk_size=16384):
            size += len(chunk)
            if size > MAX_BYTES or time.monotonic() - started > 15:
                raise FilterError('CleanCut filter response exceeded size or time limit')
            chunks.append(chunk)
        return b''.join(chunks)
    except FilterError:
        raise
    except Exception:
        raise FilterError('Could not reach your CleanCut Studio server; check the URL and network') from None
    finally:
        if response is not None:
            response.close()
        if session is not None:
            session.close()


def _parse_summary_row(row, imdb, media_type, season=None, episode=None):
    if not isinstance(row, dict):
        return None
    fid = str(row.get('id') or '')
    if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', fid):
        return None
    if str(row.get('imdb') or '').lower() != str(imdb).lower():
        return None
    if str(row.get('media_type') or 'movie').lower() != media_type:
        return None
    if media_type == 'episode':
        try:
            if (episode_number(row.get('season')) != episode_number(season) or
                    episode_number(row.get('episode'), 1) != episode_number(episode, 1)):
                return None
        except FilterError:
            return None

    raw_cats = row.get('category_counts')
    cat_counts = {}
    if isinstance(raw_cats, dict):
        for k, v in list(raw_cats.items())[:20]:
            try:
                cnt = int(v)
            except (TypeError, ValueError):
                continue
            if cnt > 0:
                cat_counts[_clean_display(k, 40)] = cnt

    raw_ints = row.get('intensity_counts')
    int_counts = {}
    if isinstance(raw_ints, dict):
        for k, v in list(raw_ints.items())[:10]:
            try:
                cnt = int(v)
            except (TypeError, ValueError):
                continue
            if cnt > 0:
                int_counts[_clean_display(k, 24).lower()] = cnt

    sample_scenes = []
    if isinstance(row.get('sample_scenes'), list):
        for sc in row['sample_scenes'][:20]:
            if not isinstance(sc, dict):
                continue
            try:
                start_s = max(0.0, float(sc.get('start') or 0.0))
                end_s = max(start_s, float(sc.get('end') or start_s))
            except (TypeError, ValueError):
                continue
            sc_cats = [_clean_display(c, 32) for c in (sc.get('categories') or [])[:3]]
            sample_scenes.append({
                'start': start_s,
                'end': end_s,
                'action': 'mute' if sc.get('action') == 'mute' else 'skip',
                'categories': [c for c in sc_cats if c],
                'intensity': _clean_display(sc.get('intensity') or '', 20).lower(),
                'situation': _clean_display(sc.get('situation') or '', 96),
                'reason': _clean_display(sc.get('reason') or '', 120),
            })

    ref_time = row.get('reference_time')
    try:
        ref_time = float(ref_time) if ref_time is not None else None
    except (TypeError, ValueError):
        ref_time = None

    return {
        'id': fid,
        'title': _clean_display(row.get('title') or imdb),
        'version_label': _clean_display(row.get('version_label') or ''),
        'edition': _clean_display(row.get('edition') or 'Standard Release'),
        'author': _clean_display(row.get('author') or ''),
        'notes': _clean_display(row.get('notes') or '', 240),
        'skip_count': int(row.get('skip_count') or 0),
        'mute_count': int(row.get('mute_count') or 0),
        'segment_count': int(row.get('segment_count') or 0),
        'skip_seconds': max(0.0, float(row.get('skip_seconds') or 0.0)),
        'mute_seconds': max(0.0, float(row.get('mute_seconds') or 0.0)),
        'category_counts': cat_counts,
        'intensity_counts': int_counts,
        'max_intensity': _clean_display(row.get('max_intensity') or '', 20).lower(),
        'min_intensity': _clean_display(row.get('min_intensity') or '', 20).lower(),
        'has_reference': bool(row.get('has_reference') or ref_time is not None),
        'has_anchors': bool(row.get('has_anchors')),
        'reference_time': ref_time,
        'reference_desc': _clean_display(row.get('reference_desc') or '', 120),
        'sample_scenes': sample_scenes,
    }


def fetch_custom_list(base_url, media_type, imdb, season=None, episode=None, request=None, timeout=(3.5, 8.0)):
    """Query CleanCut Studio for saved filters matching this title."""
    if not re.fullmatch(r'tt\d{7,10}', str(imdb or '')):
        raise FilterError('CleanCut lookup requires a valid IMDb ID')
    if media_type not in ('movie', 'episode'):
        raise FilterError('CleanCut supports movies and single episodes only')
    params = [('imdb', str(imdb)), ('type', media_type)]
    if media_type == 'episode':
        params.append(('season', str(episode_number(season))))
        params.append(('episode', str(episode_number(episode, 1))))
    raw = _read_bounded(base_url, '/api/filters?' + urlencode(params), request=request, timeout=timeout)
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError):
        raise FilterError('CleanCut Studio server returned invalid JSON') from None
    items = payload.get('filters') if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise FilterError('CleanCut Studio server returned an invalid filter list')
    result = []
    for row in items[:60]:
        parsed = _parse_summary_row(row, imdb, media_type, season=season, episode=episode)
        if parsed is not None:
            result.append(parsed)
    return result


def check_custom_availability(base_url, cache_path, media_type, imdb, season=None, episode=None,
                              request=None, live=True, timeout=(1.5, 3.0)):
    """Check whether CleanCut Studio has filters for this title (short-lived SQLite cache)."""
    raw_server = str(base_url or '').strip()
    if not raw_server:
        return ('unconfigured', [])
    try:
        server = normalize_server_url(raw_server)
    except FilterError:
        return ('unconfigured', [])
    if media_type not in ('movie', 'episode') or not re.fullmatch(r'tt\d{7,10}', str(imdb or '')):
        return ('missing', [])
    ep_key = '%s:%s' % (episode_number(season), episode_number(episode, 1)) if media_type == 'episode' else ''
    cache_key = '%s|%s|%s|%s' % (server, media_type, str(imdb).lower(), ep_key)
    now = time.time()

    if cache_path:
        try:
            with closing(sqlite3.connect('file:' + cache_path + '?mode=ro', uri=True, timeout=0.2)) as conn, conn as db:
                row = db.execute('SELECT fetched, state, payload FROM cleancut_status WHERE key=?', (cache_key,)).fetchone()
            if row:
                fetched, state, payload_text = row
                ttl = {'available': 60, 'missing': 45, 'unavailable': 20}.get(state, 0)
                if 0 <= now - float(fetched) < ttl:
                    cached_items = json.loads(payload_text) if payload_text else []
                    if isinstance(cached_items, list):
                        return (state, cached_items)
        except (sqlite3.Error, ValueError, TypeError):
            pass

    if not live:
        return ('unknown', [])

    try:
        items = fetch_custom_list(server, media_type, imdb, season=season, episode=episode,
                                  request=request, timeout=timeout)
        state = 'available' if items else 'missing'
    except Exception:
        items = []
        state = 'unavailable'

    if cache_path:
        try:
            with closing(sqlite3.connect(cache_path, timeout=0.5)) as conn, conn as db:
                db.execute('CREATE TABLE IF NOT EXISTS cleancut_status (key TEXT PRIMARY KEY, fetched REAL, state TEXT, payload TEXT)')
                db.execute('INSERT OR REPLACE INTO cleancut_status VALUES (?, ?, ?, ?)',
                           (cache_key, now, state, json.dumps(items)))
                db.execute('DELETE FROM cleancut_status WHERE fetched < ?', (now - 86400,))
        except sqlite3.Error:
            pass
    return (state, items)


def fetch_custom_anchors(base_url, filter_id, request=None, timeout=(3.5, 8.0)):
    """Fetch compact source dialogue anchor SRT from CleanCut Studio for automatic stream alignment."""
    if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(filter_id or '')):
        return ''
    try:
        raw = _read_bounded(base_url, '/api/filters/%s/anchors' % filter_id, request=request, timeout=timeout)
        text = raw.decode('utf-8-sig', 'replace').strip()
        return text if '-->' in text else ''
    except Exception:
        return ''


def fetch_custom_mcf(base_url, filter_id, media_type, imdb, season=None, episode=None, episode_imdb='', request=None):
    """Download a standard MCF 1.1.0 filter file from the user's Filter Studio server."""
    if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(filter_id or '')):
        raise FilterError('Invalid custom filter identifier')
    raw = _read_bounded(base_url, '/api/filters/%s.mcf' % filter_id, request=request)
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeError:
        raise FilterError('Custom filter file is not valid UTF-8 text') from None
    data = parse_mcf(text)
    data['source'] = 'CleanCut'
    data['metadata']['fingerprint'] = hashlib.sha256(raw).hexdigest()
    data['metadata']['filename'] = '%s.mcf' % filter_id
    validate_identity(media_type, imdb, season, episode, data['metadata'],
                      data['metadata']['filename'], episode_imdb)
    return data


def browse_custom(base_url, player, control, request=None, prefetched_items=None):
    """Kodi UI flow: fetch matching filters from CleanCut Studio and download the chosen MCF."""
    server = normalize_server_url(base_url)
    is_episode = player.media_type == 'episode'
    season = player.season if is_episode else None
    episode = player.episode if is_episode else None
    meta = getattr(player, 'meta', None)
    episode_imdb = meta.get('episode_imdb', '') if isinstance(meta, dict) else ''

    progress = control.progressDialog
    if prefetched_items is not None:
        items = list(prefetched_items)
    else:
        progress.create('CleanCut', 'Checking CleanCut Studio for saved filters...')
        try:
            items = fetch_custom_list(server, player.media_type, player.imdb, season, episode, request=request)
        finally:
            progress.close()
    if not items:
        raise FilterError('No saved CleanCut filters found for ' + str(player.name))

    from resources.lib.modules.family_filter_picker_ui import choose_cleancut_version
    chosen = choose_cleancut_version(str(player.name), items, control)

    progress.create('CleanCut', 'Downloading CleanCut filter...')
    try:
        data = fetch_custom_mcf(server, chosen['id'], player.media_type, player.imdb,
                                season, episode, episode_imdb, request=request)
    finally:
        progress.close()
    meta_out = data['metadata']
    meta_out['custom_filter_id'] = chosen['id']
    meta_out['custom_server'] = server
    meta_out['has_anchors'] = bool(chosen.get('has_anchors'))
    meta_out['_cleancut_reviewed'] = bool(chosen.get('_picker_reviewed'))
    meta_out['_cleancut_open_timing'] = (chosen.get('_picker_action') == 'timing')
    meta_out['_anchor_fetcher'] = lambda: fetch_custom_anchors(server, chosen['id'], request=request)
    return data
