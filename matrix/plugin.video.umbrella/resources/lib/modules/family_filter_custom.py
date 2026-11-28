# -*- coding: utf-8 -*-
"""Custom Filter Studio server provider (downloads standard MCF 1.1.0 filters).

Never sends stream URLs, headers, signed tokens, or filenames — only title IMDb
ID, media type, and exact season/episode numbers.
"""
import hashlib
import json
import re
import time
from urllib.parse import urlencode, urlsplit

from resources.lib.modules.family_filters import FilterError, MAX_BYTES, parse_mcf
from resources.lib.modules.family_filter_timing import episode_number, validate_identity


def normalize_server_url(raw_url):
    """Validate and normalize a user-configured Custom Filter Studio URL."""
    url = str(raw_url or '').strip().rstrip('/')
    if not url:
        raise FilterError('Configure a Custom Filter Studio server URL in Family Filters settings first')
    if re.search(r'[\x00-\x20\x7f\\]', url) or len(url) > 512:
        raise FilterError('Invalid Custom Filter Studio server URL')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or
            parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise FilterError('Use an http(s) Custom Filter Studio server URL without embedded credentials or query strings')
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
            raise FilterError('Custom filter was not found on your Filter Studio server')
        if response.status_code != 200:
            raise FilterError('Custom Filter Studio server returned HTTP %s' % response.status_code)
        length = response.headers.get('Content-Length')
        if length and (not str(length).isdigit() or int(length) > MAX_BYTES):
            raise FilterError('Custom filter response exceeds 2 MiB limit')
        chunks, size, started = [], 0, time.monotonic()
        for chunk in response.iter_content(chunk_size=16384):
            size += len(chunk)
            if size > MAX_BYTES or time.monotonic() - started > 15:
                raise FilterError('Custom filter response exceeded size or time limit')
            chunks.append(chunk)
        return b''.join(chunks)
    except FilterError:
        raise
    except Exception:
        raise FilterError('Could not reach your Custom Filter Studio server; check the URL and network') from None
    finally:
        if response is not None:
            response.close()
        if session is not None:
            session.close()


def fetch_custom_list(base_url, media_type, imdb, season=None, episode=None, request=None):
    """Query the user's Filter Studio server for saved filters matching this title."""
    if not re.fullmatch(r'tt\d{7,10}', str(imdb or '')):
        raise FilterError('Custom Filter Studio lookup requires a valid IMDb ID')
    if media_type not in ('movie', 'episode'):
        raise FilterError('Custom Filter Studio supports movies and single episodes only')
    params = [('imdb', str(imdb)), ('type', media_type)]
    if media_type == 'episode':
        params.append(('season', str(episode_number(season))))
        params.append(('episode', str(episode_number(episode, 1))))
    raw = _read_bounded(base_url, '/api/filters?' + urlencode(params), request=request)
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError):
        raise FilterError('Custom Filter Studio server returned invalid JSON') from None
    items = payload.get('filters') if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise FilterError('Custom Filter Studio server returned an invalid filter list')
    result = []
    for row in items[:60]:
        if not isinstance(row, dict):
            continue
        fid = str(row.get('id') or '')
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', fid):
            continue
        if str(row.get('imdb') or '').lower() != str(imdb).lower():
            continue
        if str(row.get('media_type') or 'movie').lower() != media_type:
            continue
        if media_type == 'episode':
            try:
                if (episode_number(row.get('season')) != episode_number(season) or
                        episode_number(row.get('episode'), 1) != episode_number(episode, 1)):
                    continue
            except FilterError:
                continue
        result.append({
            'id': fid,
            'title': _clean_display(row.get('title') or imdb),
            'version_label': _clean_display(row.get('version_label') or ''),
            'edition': _clean_display(row.get('edition') or 'Standard Release'),
            'author': _clean_display(row.get('author') or ''),
            'notes': _clean_display(row.get('notes') or '', 240),
            'skip_count': int(row.get('skip_count') or 0),
            'mute_count': int(row.get('mute_count') or 0),
            'segment_count': int(row.get('segment_count') or 0),
        })
    return result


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
    data['source'] = 'Custom Filter Studio'
    data['metadata']['fingerprint'] = hashlib.sha256(raw).hexdigest()
    data['metadata']['filename'] = '%s.mcf' % filter_id
    validate_identity(media_type, imdb, season, episode, data['metadata'],
                      data['metadata']['filename'], episode_imdb)
    return data


def browse_custom(base_url, player, control, request=None):
    """Kodi UI flow: fetch matching filters from the user's Filter Studio and download the chosen MCF."""
    server = normalize_server_url(base_url)
    is_episode = player.media_type == 'episode'
    season = player.season if is_episode else None
    episode = player.episode if is_episode else None
    meta = getattr(player, 'meta', None)
    episode_imdb = meta.get('episode_imdb', '') if isinstance(meta, dict) else ''

    progress = control.progressDialog
    progress.create('Custom Filter Studio', 'Checking your Filter Studio for saved filters...')
    try:
        items = fetch_custom_list(server, player.media_type, player.imdb, season, episode, request=request)
    finally:
        progress.close()
    if not items:
        raise FilterError('No saved filters found on your Filter Studio server for ' + str(player.name))

    if len(items) == 1:
        chosen = items[0]
    else:
        labels = []
        for item in items:
            counts = '%d skip / %d mute' % (item['skip_count'], item['mute_count'])
            ver = (item['version_label'] + ' · ') if item.get('version_label') else ''
            author = (' · ' + item['author']) if item['author'] else ''
            labels.append('%s%s (%s%s)' % (ver, item['edition'], counts, author))
        idx = control.dialog.select('Choose a filter version from Filter Studio', labels)
        if type(idx) is not int or idx < 0 or idx >= len(items):
            raise FilterError('Custom filter selection cancelled')
        chosen = items[idx]

    progress.create('Custom Filter Studio', 'Downloading filter file...')
    try:
        return fetch_custom_mcf(server, chosen['id'], player.media_type, player.imdb,
                                season, episode, episode_imdb, request=request)
    finally:
        progress.close()
