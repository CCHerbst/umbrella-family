# -*- coding: utf-8 -*-
"""Pre-playback OpenSubtitles retrieval; no player access or silent fallback.

Protocol: https://ai.opensubtitles.com/api-docs (OpenSubtitles REST v1).
Use a configured Family application key, not the inherited upstream app key.
Only title identity/language are sent; stream URLs and filenames stay local.
"""
import gzip
import hashlib
import io
import json
import os
import re
import time
from difflib import SequenceMatcher
from threading import Lock
from urllib.parse import unquote, urljoin, urlsplit

from resources.lib.modules.family_filters import FilterError, MAX_BYTES, subtitle_mutes
from resources.lib.modules.family_filter_timing import episode_number, validate_identity

API_HOSTS = frozenset(('api.opensubtitles.com', 'vip-api.opensubtitles.com'))
DOWNLOAD_HOSTS = frozenset(('www.opensubtitles.com', 'dl.opensubtitles.com'))
PUBLIC_SEARCH_HOSTS = frozenset(('opensubtitles-v3.strem.io',))
REST_SEARCH_HOSTS = frozenset(('rest.opensubtitles.org',))
PUBLIC_DOWNLOAD_HOSTS = frozenset(('dl.opensubtitles.org',))
REST_USER_AGENT = 'TemporaryUserAgent'
_ALT_CUT_RE = re.compile(r'(?i)\b(extended|director.?s?.?cut|final.?cut|unrated|special.?edition|ultimate.?edition)\b')
_FOREIGN_SUB_RE = re.compile(
    r'(?i)(?:^|[\s._(\[-])(?:rus|ukr|exkinoray|iva|ita|fra|fre|fr|anglais|ingles|ger|deu|spa|esp|pol|tur|kor|chi|hin|hindi|dual|multi|dub|cam|hdcam|hdts|telesync)(?:$|[\s._)\]-])'
)
_GENERIC_RELEASE_TOKENS = frozenset((
    'mkv', 'mp4', 'avi', 'srt', 'vtt', 'ass', 'eng', 'en', 'english', 'sdh', 'hi', 'cc',
    '1080p', '720p', '2160p', '480p', '4k', 'uhd', 'hdr', 'hdr10', 'hdr10plus', 'dv', 'dovi',
    'x264', 'x265', 'h264', 'h265', 'avc', 'hevc', 'av1', 'xvid', 'divx', '10bit', '8bit',
    'aac', 'aac2', 'aac5', 'ddp', 'ddp5', 'dd5', 'ac3', 'eac3', 'dts', 'dtshd', 'dtsma', 'truehd', 'atmos',
    'bluray', 'blu', 'ray', 'bdrip', 'brrip', 'webrip', 'webdl', 'web', 'hdtv', 'hdtvrip', 'dvdrip',
    'hdrip', 'remux', 'repack', 'proper', 'open', 'matte', 'imax', '3d', 'hsbs', 'sbs',
    'sub', 'subs', 'subtitle', 'subtitles', 'movie', 'film', 'the', 'and', 'for', 'with',
))
MAX_RESULTS = 60
_PACE_LOCK = Lock()
_LAST_REQUEST = 0.0


class SubtitleCancelled(FilterError):
    pass


def clean_text(value, limit=200):
    """Remote text is display-only: strip Kodi markup and control characters."""
    if not isinstance(value, str):
        return ''
    return re.sub(r'[\[\]\x00-\x1f\x7f]', '', value)[:limit]


def imdb_number(value):
    if isinstance(value, bool):
        raise FilterError('Subtitles require a valid IMDb identity')
    match = re.fullmatch(r'(?:tt)?(\d{1,10})', str(value))
    if not match or int(match[1]) <= 0:
        raise FilterError('Subtitles require a valid IMDb identity')
    return int(match[1])


def language_code(value):
    value = str(value or '').strip().lower()
    if not re.fullmatch(r'[a-z]{2,3}(?:-[a-z]{2})?', value):
        raise FilterError('Set a subtitle language code, for example en or pt-br')
    return value


def identity(media_type, imdb, season=None, episode=None, episode_imdb=''):
    if not re.fullmatch(r'tt\d{7,10}', str(imdb)):
        raise FilterError('Automatic subtitles require an IMDb movie or show ID')
    result = {'type': media_type, 'imdb': imdb}
    if media_type == 'episode':
        result.update(season=episode_number(season), episode=episode_number(episode, 1))
        if episode_imdb:
            if not re.fullmatch(r'tt\d{7,10}', str(episode_imdb)):
                raise FilterError('Invalid IMDb episode ID')
            result['episode_imdb'] = episode_imdb
    elif media_type != 'movie':
        raise FilterError('Automatic subtitles support movies and single episodes only')
    return result


def search_parameters(expected, language, moviehash=None):
    params = {'languages': language_code(language), 'foreign_parts_only': 'exclude',
              'ai_translated': 'exclude', 'machine_translated': 'exclude', 'page': 1}
    if expected['type'] == 'movie':
        params.update(type='movie', imdb_id=imdb_number(expected['imdb']))
    else:
        params.update(type='episode', parent_imdb_id=imdb_number(expected['imdb']),
                      season_number=expected['season'], episode_number=expected['episode'])
    if moviehash is not None:
        cleaned = str(moviehash).strip().lower()
        if re.fullmatch(r'[0-9a-f]{16}', cleaned):
            params['moviehash'] = cleaned
    return params


def candidates(payload, expected, language, release):
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
        raise FilterError('OpenSubtitles returned an invalid search response')
    if len(payload['data']) > MAX_RESULTS:
        raise FilterError('Too many subtitle results in one response')
    language = language_code(language)
    result, seen = [], set()
    for row in payload['data']:
        try:
            attrs = row['attributes']
            feature = attrs['feature_details']
            if str(attrs.get('language', '')).lower() != language:
                continue
            # Forced-only captions cannot cover dialogue. Reject translations
            # flagged by the provider; absent optional flags make no guarantee.
            if attrs.get('foreign_parts_only') is not False:
                continue
            if attrs.get('ai_translated', False) is not False or attrs.get('machine_translated', False) is not False:
                continue
            if feature['feature_type'].lower() != expected['type']:
                continue
            metadata = {'type': expected['type']}
            if expected['type'] == 'movie':
                if imdb_number(feature['imdb_id']) != imdb_number(expected['imdb']):
                    continue
                metadata['imdb'] = expected['imdb']
            else:
                if (imdb_number(feature['parent_imdb_id']) != imdb_number(expected['imdb']) or
                        episode_number(feature['season_number']) != expected['season'] or
                        episode_number(feature['episode_number'], 1) != expected['episode']):
                    continue
                if expected.get('episode_imdb') and imdb_number(feature['imdb_id']) != imdb_number(expected['episode_imdb']):
                    continue
                metadata.update(showimdb=expected['imdb'], season=expected['season'], episode=expected['episode'])
            files = attrs['files']
            # Multi-disc subtitles need concatenation, which this path cannot verify.
            if not isinstance(files, list) or len(files) != 1:
                continue
            file = files[0]
            file_id = file['file_id']
            if type(file_id) is not int or file_id <= 0 or file_id in seen:
                continue
            filename = file['file_name']
            edition = attrs.get('release') or filename
            if not isinstance(filename, str) or not filename or not isinstance(edition, str):
                continue
            validate_identity(expected['type'], expected['imdb'], expected.get('season'), expected.get('episode'),
                              metadata, filename + ' ' + edition, expected.get('episode_imdb', ''))
            if re.search(r'(?i)(?:^|[ ._-])(?:cd|disc|disk)[ ._-]*\d', filename + ' ' + edition):
                continue
            hash_match = attrs.get('moviehash_match') is True
            filename, edition = clean_text(filename), clean_text(edition)
            metadata.update(filename=filename, edition=edition, title=clean_text(feature.get('movie_name') or feature.get('title')),
                            author=clean_text((attrs.get('uploader') or {}).get('name')), language=language,
                            provider='OpenSubtitles', provider_file_id=file_id, moviehash_match=hash_match,
                            notes=('OpenSubtitles binary file-hash matched this stream; review completeness and timing.'
                                   if hash_match else
                                   'Provider identity matched; edition, completeness and timing remain unverified.'))
            # Ranking is local convenience only, never a confidence/safety score.
            score = max(SequenceMatcher(None, release.lower()[:250], name.lower()).ratio()
                        for name in (filename, edition))
            result.append({'file_id': file_id, 'metadata': metadata, 'score': score, 'hash_match': hash_match})
            seen.add(file_id)
        except (KeyError, TypeError, ValueError, AttributeError, FilterError):
            continue  # One malformed/contradictory record must not become a candidate.
    return sorted(result, key=lambda row: (0 if row['hash_match'] else 1, -row['score'], row['file_id']))


def safe_url(value, hosts):
    try:
        parsed = urlsplit(value)
        if (not isinstance(value, str) or len(value) > 8192 or re.search(r'[\x00-\x20\x7f\\]', value) or
                parsed.scheme != 'https' or parsed.hostname not in hosts or parsed.port not in (None, 443) or
                parsed.username or parsed.password or parsed.fragment):
            raise ValueError()
    except (TypeError, ValueError):
        raise FilterError('Subtitle service supplied an unsafe URL; use manual import')
    return value


class Client:
    def __init__(self, api_key, username, password, version, request=None, cancelled=None, wait=None):
        if not all(isinstance(v, str) and v.strip() for v in (api_key, username, password)):
            raise FilterError('Set the Family subtitle API key and your OpenSubtitles username/password in Settings first')
        if not isinstance(version, str) or not version.strip() or any('\r' in v or '\n' in v for v in (api_key, version)):
            raise FilterError('Invalid subtitle API configuration')
        self.api_key, self.username, self.password = api_key.strip(), username, password
        self.version = version
        self.host, self.token = 'api.opensubtitles.com', ''
        self.cancelled = cancelled or (lambda: False)
        self.wait = wait or (lambda seconds: time.sleep(seconds))
        self.session = None
        if request is None:
            from requests import Session
            self.session = Session()
            self.session.trust_env = False  # No ambient .netrc credentials/proxy auth.
            request = self.session.request
        self.request = request

    def close(self):
        self.token = self.password = self.api_key = ''
        if self.session is not None:
            self.session.close()

    def check(self):
        if self.cancelled():
            raise SubtitleCancelled('Subtitle retrieval cancelled; playback was not started')

    def _fetch(self, method, url, headers, **kwargs):
        global _LAST_REQUEST
        response = None
        try:
            with _PACE_LOCK:
                self.check()
                pause = max(0, 1.0 - (time.monotonic() - _LAST_REQUEST))
                if pause:
                    self.wait(pause)
                    self.check()
                _LAST_REQUEST = time.monotonic()
            if self.session is not None:
                self.session.cookies.clear()
            response = self.request(method, url, headers=headers, timeout=(3.05, 6.05),
                                    stream=True, allow_redirects=False, **kwargs)
            self.check()
            status = response.status_code
            if status in (301, 302, 303, 307, 308):
                return None, response.headers.get('Location', '')
            if status in (401, 403):
                raise FilterError('OpenSubtitles rejected the credentials or API access; check settings. No automatic retry.')
            if status in (406, 429):
                raise FilterError('OpenSubtitles download allowance or rate limit reached; try later or import a file')
            if status != 200:
                raise FilterError('Subtitle service unavailable (HTTP %s); playback was not started' % status)
            length = response.headers.get('Content-Length')
            if length and (not str(length).isdigit() or int(length) > MAX_BYTES):
                raise FilterError('Subtitle response exceeds the size limit')
            chunks, size, started = [], 0, time.monotonic()
            for chunk in response.iter_content(chunk_size=16384):
                self.check()
                size += len(chunk)
                if size > MAX_BYTES or time.monotonic() - started > 15:
                    raise FilterError('Subtitle response exceeded its size or time limit')
                chunks.append(chunk)
            return b''.join(chunks), None
        except FilterError:
            raise
        except Exception:
            # Requests exceptions can contain tokens, passwords, or signed URLs.
            raise FilterError('Could not retrieve subtitles; playback was not started') from None
        finally:
            if response is not None:
                response.close()

    def api(self, method, endpoint, **kwargs):
        url = 'https://' + self.host + '/api/v1/' + endpoint
        headers = {'Api-Key': self.api_key, 'User-Agent': 'UmbrellaFamily v' + self.version,
                   'Accept': 'application/json', 'Content-Type': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        for attempt in range(2):
            body, redirect = self._fetch(method, url, headers, **kwargs)
            if body is not None:
                try:
                    result = json.loads(body.decode('utf-8'))
                    if not isinstance(result, dict):
                        raise ValueError()
                    return result
                except (ValueError, UnicodeError):
                    raise FilterError('Subtitle service returned invalid JSON') from None
            # Never replay login credentials or quota-consuming download POSTs.
            if method != 'GET' or attempt or not redirect:
                raise FilterError('Unexpected subtitle service redirect')
            url = safe_url(urljoin(url, redirect), API_HOSTS)
        raise FilterError('Subtitle service redirect limit reached')

    def login(self):
        result = self.api('POST', 'login', json={'username': self.username, 'password': self.password})
        host, token = result.get('base_url'), result.get('token')
        if host not in API_HOSTS or not isinstance(token, str) or not token or re.search(r'\s', token):
            raise FilterError('Invalid subtitle authentication response')
        self.host, self.token = host, token

    def search(self, expected, language, release, moviehash=None):
        self.login()
        if moviehash:
            params = search_parameters(expected, language, moviehash=moviehash)
            rows = candidates(self.api('GET', 'subtitles', params=params), expected, language, release)
            if rows:
                return rows
        params = search_parameters(expected, language)
        return candidates(self.api('GET', 'subtitles', params=params), expected, language, release)

    def download_srt(self, candidate):
        file_id = candidate['file_id']
        if type(file_id) is not int or file_id <= 0:
            raise FilterError('Invalid subtitle file selection')
        # Request SRT without FPS conversion or provider-side timing guesses.
        result = self.api('POST', 'download', json={'file_id': file_id, 'sub_format': 'srt'})
        url = safe_url(result.get('link'), DOWNLOAD_HOSTS)
        for attempt in range(3):
            # Never forward the application key, account token, or source headers.
            body, redirect = self._fetch('GET', url, {'User-Agent': 'UmbrellaFamily v' + self.version})
            if body is not None:
                try:
                    text = body.decode('utf-8-sig')
                except UnicodeError:
                    raise FilterError('Downloaded subtitles are not UTF-8 text') from None
                return text, body
            if not redirect or attempt == 2:
                raise FilterError('Subtitle download redirect limit reached')
            url = safe_url(urljoin(url, redirect), DOWNLOAD_HOSTS)
        raise FilterError('Subtitle download failed')

    def download(self, candidate, words):
        text, body = self.download_srt(candidate)
        parsed = subtitle_mutes(text, words)
        parsed['metadata'].update(candidate['metadata'])
        parsed['metadata']['fingerprint'] = hashlib.sha256(body).hexdigest()
        parsed['raw_text'] = text
        parsed['source'] = 'OpenSubtitles word silencing'
        return parsed


def retrieve(player, stream_url, control, stream_info=None):
    """Kodi UI boundary. Playback remains stopped until existing filter review."""
    meta = getattr(player, 'meta', None)
    episode_imdb = meta.get('episode_imdb', '') if isinstance(meta, dict) else ''
    expected = identity(player.media_type, player.imdb, getattr(player, 'season', None),
                        getattr(player, 'episode', None), episode_imdb)
    language = language_code(control.setting('family.subtitle_language') or 'en')
    words = control.setting('family.words')
    if not str(words or '').strip():
        raise FilterError('Configure the words to silence before downloading subtitles')
    release = unquote(os.path.basename(urlsplit(stream_url.split('|', 1)[0]).path))[:250]
    moviehash = stream_info.get('moviehash') if isinstance(stream_info, dict) else None
    progress = control.progressDialog
    client = Client(control.setting('family.subtitle_api_key'), control.setting('opensubsusername'),
                    control.setting('opensubspassword'), control.getUmbrellaVersion(),
                    cancelled=lambda: control.monitor.abortRequested() or progress.iscanceled(),
                    wait=control.monitor.waitForAbort)
    try:
        progress.create('Family subtitle lookup',
                        'Searching OpenSubtitles (file hash + title)...' if moviehash
                        else 'Searching OpenSubtitles for this title and language...')
        try:
            rows = client.search(expected, language, release, moviehash=moviehash) if moviehash else client.search(expected, language, release)
        finally:
            progress.close()
        if not rows:
            raise FilterError('No eligible subtitles found on the first results page. Choose a local matching SRT/VTT file.')
        labels = ['%s%s | %s | %s' % ('[HASH MATCH] ' if row.get('hash_match') else '',
                  language, row['metadata']['edition'], row['metadata']['filename']) for row in rows]
        selected = control.dialog.select('Choose subtitle edition - timing UNVERIFIED', labels)
        if type(selected) is not int or selected < 0 or selected >= len(rows):
            raise SubtitleCancelled('Subtitle selection cancelled; playback was not started')
        row = rows[selected]
        if not control.dialog.yesno('Download subtitles for Family Filters?',
                'Title: %s\nRelease: %s\nLanguage: %s\n\nThis uses your OpenSubtitles download allowance. '
                'It is not a verified timing or complete-dialogue match. Download and review before playback?' %
                (row['metadata']['title'], row['metadata']['edition'], language)):
            raise SubtitleCancelled('Subtitle download cancelled; playback was not started')
        progress.create('Family subtitle download', 'Downloading and checking subtitles...')
        try:
            return client.download(row, words)
        finally:
            progress.close()
    finally:
        client.close()


def public_search_url(expected, moviehash=None, video_size=None):
    """Build a zero-account Stremio OpenSubtitles v3 catalog URL (no stream URL/filename sent)."""
    if expected['type'] == 'movie':
        target = 'movie/' + expected['imdb']
    else:
        target = 'series/%s:%d:%d' % (expected['imdb'], expected['season'], expected['episode'])
    extra = []
    if moviehash is not None:
        cleaned = str(moviehash).strip().lower()
        if re.fullmatch(r'[0-9a-f]{16}', cleaned):
            extra.append('videoHash=' + cleaned)
    if video_size is not None:
        try:
            size_val = int(video_size)
            if size_val > 0:
                extra.append('videoSize=%d' % size_val)
        except (TypeError, ValueError):
            pass
    suffix = ('/' + '&'.join(extra) + '.json') if extra else '.json'
    return safe_url('https://opensubtitles-v3.strem.io/subtitles/' + target + suffix, PUBLIC_SEARCH_HOSTS)


def _language_iso2_set(language):
    from resources.lib.modules.family_filter_sync import ISO639_1_TO_2
    base = language_code(language).split('-')[0]
    codes = set(ISO639_1_TO_2.get(base, (base,)))
    codes.add(base)
    return codes


def public_candidates(payload, expected, language, release, stream_fps=None):
    """Validate and rank public OpenSubtitles v3 subtitle candidates locally."""
    if not isinstance(payload, dict) or not isinstance(payload.get('subtitles'), list):
        raise FilterError('Public subtitle catalog returned an invalid response')
    wanted_langs = _language_iso2_set(language)
    result, seen = [], set()
    for row in payload['subtitles'][:MAX_RESULTS * 2]:
        try:
            if not isinstance(row, dict):
                continue
            row_lang = str(row.get('lang') or '').strip().lower()
            if row_lang not in wanted_langs:
                continue
            if expected['type'] == 'episode':
                if (episode_number(row.get('season')) != expected['season'] or
                        episode_number(row.get('episode'), 1) != expected['episode']):
                    continue
            raw_url = str(row.get('url') or '')
            match = re.search(r'/file/(\d{1,12})(?:$|[/?])', raw_url)
            if not match:
                continue
            file_id = int(match.group(1))
            if file_id <= 0 or file_id in seen:
                continue
            filename = str(row.get('subtitleFileName') or ('subtitle-%d.srt' % file_id))
            edition = str(row.get('movieReleaseName') or filename)
            metadata = {'type': expected['type']}
            if expected['type'] == 'movie':
                metadata['imdb'] = expected['imdb']
            else:
                metadata.update(showimdb=expected['imdb'], season=expected['season'], episode=expected['episode'])
            validate_identity(expected['type'], expected['imdb'], expected.get('season'), expected.get('episode'),
                              metadata, filename + ' ' + edition, expected.get('episode_imdb', ''))
            if re.search(r'(?i)(?:^|[ ._-])(?:cd|disc|disk)[ ._-]*\d', filename + ' ' + edition):
                continue
            fps_val = None
            fps_milli = row.get('fpsMilli')
            if isinstance(fps_milli, (int, float)) and 10000 <= fps_milli <= 120000:
                fps_val = fps_milli / 1000.0
            fps_match = bool(stream_fps and fps_val and abs(fps_val - float(stream_fps)) <= 0.15)
            hash_match = str(row.get('m') or '').lower() == 'h'
            filename_clean = clean_text(filename)
            edition_clean = clean_text(edition)
            metadata.update(
                filename=filename_clean,
                edition=edition_clean,
                language=language,
                provider='OpenSubtitles Public',
                provider_file_id=file_id,
                moviehash_match=hash_match,
                notes=('Binary file-hash matched this stream; review completeness and timing.'
                       if hash_match else
                       'Zero-account public caption lookup; review timing and completeness before family viewing.'),
            )
            score = max(SequenceMatcher(None, release.lower()[:250], name.lower()).ratio()
                        for name in (filename_clean, edition_clean))
            result.append({
                'file_id': file_id,
                'metadata': metadata,
                'score': score,
                'hash_match': hash_match,
                'fps': fps_val,
                'fps_match': fps_match,
            })
            seen.add(file_id)
        except (KeyError, TypeError, ValueError, AttributeError, FilterError):
            continue
    return sorted(result, key=lambda item: (0 if item['hash_match'] else 1,
                                            0 if item['fps_match'] else 1,
                                            -item['score'], item['file_id']))


def _clean_public_srt(text):
    """Normalize minor real-world SRT quirks (empty spacer cues, X1 coords) while failing closed on non-SRT."""
    from resources.lib.modules.family_filters import timestamp
    cleaned = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n').strip()
    if '-->' not in cleaned or cleaned.lower().startswith(('<html', '<!doctype')):
        raise FilterError('Downloaded captions were not valid SRT text')
    out_blocks = []
    for block in re.split(r'\n\s*\n', cleaned):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if lines[0].strip().isdigit():
            lines.pop(0)
        if len(lines) < 2 or '-->' not in lines[0]:
            continue
        raw_start, raw_end = lines[0].split('-->', 1)
        end_parts = raw_end.strip().split()
        if not end_parts:
            continue
        try:
            start = timestamp(raw_start.strip())
            end = timestamp(end_parts[0])
        except FilterError:
            continue
        if end <= start:
            continue
        out_blocks.append('%d\n%s --> %s\n%s' % (
            len(out_blocks) + 1, raw_start.strip(), end_parts[0], '\n'.join(lines[1:])))
    if not out_blocks:
        raise FilterError('Downloaded captions contained no usable cues')
    return '\n\n'.join(out_blocks) + '\n'


class PublicClient:
    """Zero-account HTTPS client for public Auto-CC subtitle search & SRT download."""
    def __init__(self, version, request=None, cancelled=None, wait=None):
        self.version = str(version or '1.0').replace('\r', '').replace('\n', '')
        self.cancelled = cancelled or (lambda: False)
        self.wait = wait or (lambda seconds: time.sleep(seconds))
        self.session = None
        if request is None:
            from requests import Session
            self.session = Session()
            self.session.trust_env = False
            request = self.session.request
        self.request = request

    def close(self):
        if self.session is not None:
            self.session.close()

    def check(self):
        if self.cancelled():
            raise SubtitleCancelled('Subtitle retrieval cancelled; playback was not started')

    def _fetch(self, url, allowed_hosts):
        global _LAST_REQUEST
        url = safe_url(url, allowed_hosts)
        headers = {'User-Agent': 'UmbrellaFamily/' + self.version, 'Accept': '*/*'}
        for attempt in range(3):
            response = None
            try:
                with _PACE_LOCK:
                    self.check()
                    pause = max(0, 0.5 - (time.monotonic() - _LAST_REQUEST))
                    if pause:
                        self.wait(pause)
                        self.check()
                    _LAST_REQUEST = time.monotonic()
                if self.session is not None:
                    self.session.cookies.clear()
                response = self.request('GET', url, headers=headers, timeout=(3.5, 8.0),
                                        stream=True, allow_redirects=False)
                self.check()
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    redirect = response.headers.get('Location', '')
                    if not redirect or attempt == 2:
                        raise FilterError('Public caption download redirect limit reached')
                    url = safe_url(urljoin(url, redirect), allowed_hosts)
                    continue
                if status == 429:
                    raise FilterError('Public caption service rate-limited; try again shortly')
                if status != 200:
                    raise FilterError('Public caption service unavailable (HTTP %s)' % status)
                length = response.headers.get('Content-Length')
                if length and (not str(length).isdigit() or int(length) > MAX_BYTES):
                    raise FilterError('Caption response exceeds 2 MiB size limit')
                chunks, size, started = [], 0, time.monotonic()
                for chunk in response.iter_content(chunk_size=16384):
                    self.check()
                    size += len(chunk)
                    if size > MAX_BYTES or time.monotonic() - started > 15:
                        raise FilterError('Caption download exceeded size or time limit')
                    chunks.append(chunk)
                return b''.join(chunks)
            except FilterError:
                raise
            except Exception:
                raise FilterError('Could not reach public caption service') from None
            finally:
                if response is not None:
                    response.close()
        raise FilterError('Public caption download failed')

    def search(self, expected, language, release, moviehash=None, video_size=None, stream_fps=None):
        url = public_search_url(expected, moviehash=moviehash, video_size=video_size)
        body = self._fetch(url, PUBLIC_SEARCH_HOSTS)
        try:
            payload = json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeError):
            raise FilterError('Public caption catalog returned invalid JSON') from None
        return public_candidates(payload, expected, language, release, stream_fps=stream_fps)

    def download_srt(self, candidate):
        file_id = candidate['file_id']
        if type(file_id) is not int or file_id <= 0:
            raise FilterError('Invalid caption selection')
        url = 'https://dl.opensubtitles.org/en/download/subencoding-utf8/file/%d' % file_id
        body = self._fetch(url, PUBLIC_DOWNLOAD_HOSTS)
        try:
            text = body.decode('utf-8-sig')
        except UnicodeError:
            text = body.decode('cp1252', 'replace')
        return _clean_public_srt(text), body

    def download(self, candidate, words):
        cleaned_srt, body = self.download_srt(candidate)
        parsed = subtitle_mutes(cleaned_srt, words)
        parsed['metadata'].update(candidate['metadata'])
        parsed['metadata']['fingerprint'] = hashlib.sha256(body).hexdigest()
        parsed['raw_text'] = cleaned_srt
        parsed['source'] = 'Auto-CC public subtitles'
        return parsed


def _parse_hms_approx(value):
    m = re.match(r'^(\d{1,2}):(\d{2}):(\d{2})', str(value or '').strip())
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def _release_token_overlap(release_name, candidate_name):
    def _toks(text):
        return {t for t in re.findall(r'[a-z0-9]{2,}', str(text or '').lower())
                if t not in ('mkv', 'mp4', 'avi', 'srt', 'eng', 'en', '1080p', '720p', '2160p', '4k', 'x264', 'x265', 'h264', 'h265', 'hevc', 'av1', 'aac', 'ddp', 'ac3', 'dts')}
    rt = _toks(release_name)
    ct = _toks(candidate_name)
    if not rt or not ct:
        return 0.0
    return len(rt & ct) / float(max(len(rt), len(ct)))


def _distinctive_release_tokens(name, title_words=()):
    """Return distinctive release-group / encoding tokens, stripping title, year, and generic format tags."""
    ignore = set(_GENERIC_RELEASE_TOKENS) | {str(w).lower() for w in title_words if w}
    tokens = set()
    for tok in re.findall(r'[a-z0-9]{2,}', str(name or '').lower()):
        if tok in ignore:
            continue
        if re.fullmatch(r'(?:19|20)\d{2}', tok):
            continue
        if re.fullmatch(r'\d+(?:ch|bit|mb|gb|fps)?', tok):
            continue
        if len(tok) >= 3:
            tokens.add(tok)
    return tokens


def _fetch_rest_opensubtitles_auto_srt(expected, language, release, stream_info=None, request=None, cancelled=None, title_hint=''):
    """Zero-account lookup against rest.opensubtitles.org (exact binary moviehash first,
    then strict release-group + FPS match). Never guesses generic IMDb-only subtitles that
    could have mismatched/PAL timing for the user's actual stream. Returns (srt_text, label) or (None, None).
    """
    iso3_map = {'en': 'eng', 'es': 'spa', 'fr': 'fre', 'de': 'ger', 'it': 'ita', 'pt': 'por', 'nl': 'dut', 'pl': 'pol', 'ru': 'rus'}
    base_lang = language_code(language).split('-')[0]
    iso3 = iso3_map.get(base_lang, base_lang if len(base_lang) == 3 else 'eng')
    moviehash = stream_info.get('moviehash') if isinstance(stream_info, dict) else None
    video_size = stream_info.get('size') if isinstance(stream_info, dict) else None
    stream_fps = stream_info.get('fps') if isinstance(stream_info, dict) else None
    stream_dur = stream_info.get('duration') if isinstance(stream_info, dict) else None
    cancel_fn = cancelled or (lambda: False)

    session = None
    if request is None:
        from requests import Session
        session = Session()
        session.trust_env = False
        request = session.request

    def _get_bytes(url, allowed_hosts, timeout=(3.5, 8.0)):
        if cancel_fn():
            return None
        checked = safe_url(url, allowed_hosts)
        resp = None
        try:
            resp = request('GET', checked, headers={'User-Agent': REST_USER_AGENT, 'Accept': '*/*'},
                           timeout=timeout, stream=True, allow_redirects=False)
            if resp.status_code != 200:
                return None
            chunks, total = [], 0
            for chunk in resp.iter_content(chunk_size=16384):
                if cancel_fn():
                    return None
                total += len(chunk)
                if total > MAX_BYTES:
                    return None
                chunks.append(chunk)
            return b''.join(chunks)
        except Exception:
            return None
        finally:
            if resp is not None:
                resp.close()

    def _download_item(item):
        dl_url = str(item.get('SubDownloadLink') or '').strip()
        if not dl_url.startswith('https://'):
            return None
        raw = _get_bytes(dl_url, PUBLIC_DOWNLOAD_HOSTS, timeout=(3.5, 10.0))
        if not raw:
            return None
        if raw[:2] == b'\x1f\x8b':
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                    raw = gz.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    return None
            except Exception:
                return None
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeError:
            text = raw.decode('cp1252', 'replace')
        try:
            return _clean_public_srt(text)
        except FilterError:
            return None

    def _is_valid_srt_row(item):
        if not isinstance(item, dict):
            return False
        if str(item.get('SubFormat') or '').lower() != 'srt':
            return False
        if str(item.get('SubActualCD') or '1') != '1':
            return False
        fname = str(item.get('SubFileName') or '')
        if re.search(r'(?i)(?:^|[ ._-])(?:cd|disc|disk)[ ._-]*\d', fname):
            return False
        if expected['type'] == 'episode':
            try:
                if (episode_number(item.get('SeriesSeason')) != expected['season'] or
                        episode_number(item.get('SeriesEpisode'), 1) != expected['episode']):
                    return False
            except FilterError:
                return False
        return str(item.get('SubDownloadLink') or '').startswith('https://')

    try:
        # 1. Exact binary 64-bit OpenSubtitles moviehash match
        if moviehash and re.fullmatch(r'[0-9a-f]{16}', str(moviehash).strip().lower()):
            mh = str(moviehash).strip().lower()
            if video_size and int(video_size) > 0:
                hurl = 'https://rest.opensubtitles.org/search/moviebytesize-%d/moviehash-%s/sublanguageid-%s' % (
                    int(video_size), mh, iso3)
            else:
                hurl = 'https://rest.opensubtitles.org/search/moviehash-%s/sublanguageid-%s' % (mh, iso3)
            body = _get_bytes(hurl, REST_SEARCH_HOSTS)
            if body:
                try:
                    items = json.loads(body.decode('utf-8'))
                except Exception:
                    items = []
                valid = [it for it in (items if isinstance(items, list) else []) if _is_valid_srt_row(it)]
                valid.sort(key=lambda it: -int(it.get('SubDownloadsCnt') or 0) if str(it.get('SubDownloadsCnt') or '').isdigit() else 0)
                for it in valid[:2]:
                    srt = _download_item(it)
                    if srt:
                        return srt, 'Hash-matched captions'

        # 2. IMDb catalog lookup ranked by release match, FPS match, and community download count
        digits = str(imdb_number(expected['imdb'])).zfill(7)
        if expected['type'] == 'episode':
            iurl = 'https://rest.opensubtitles.org/search/episode-%d/imdbid-%s/season-%d/sublanguageid-%s' % (
                int(expected['episode']), digits, int(expected['season']), iso3)
        else:
            iurl = 'https://rest.opensubtitles.org/search/imdbid-%s/sublanguageid-%s' % (digits, iso3)
        body = _get_bytes(iurl, REST_SEARCH_HOSTS)
        if not body:
            return None, None
        try:
            items = json.loads(body.decode('utf-8'))
        except Exception:
            return None, None
        if not isinstance(items, list) or not items:
            return None, None

        stream_alt_cuts = {m.lower() for m in _ALT_CUT_RE.findall(release or '')}
        title_words = re.findall(r'[a-z0-9]{2,}', str(title_hint or '').lower())
        rel_distinct = _distinctive_release_tokens(release, title_words)
        scored = []
        for it in items:
            if not _is_valid_srt_row(it):
                continue
            fname = str(it.get('SubFileName') or '')
            rname = str(it.get('MovieReleaseName') or '')
            combined = '%s %s' % (fname, rname)
            cand_alt_cuts = {m.lower() for m in _ALT_CUT_RE.findall(combined)}
            if stream_alt_cuts != cand_alt_cuts:
                continue
            if _FOREIGN_SUB_RE.search(combined):
                continue
            last_ts = _parse_hms_approx(it.get('SubLastTS'))
            if stream_dur and last_ts and (last_ts < stream_dur * 0.60 or last_ts > stream_dur + 360):
                continue
            raw_fps = str(it.get('MovieFPS') or '').strip()
            try:
                cand_fps = float(raw_fps) if raw_fps and float(raw_fps) > 10.0 else None
            except ValueError:
                cand_fps = None
            fps_match = bool(stream_fps and cand_fps and abs(cand_fps - float(stream_fps)) <= 0.15)
            fps_conflict = bool(stream_fps and cand_fps and abs(cand_fps - float(stream_fps)) > 0.4)
            if fps_conflict:
                continue
            dl_cnt = int(it.get('SubDownloadsCnt') or 0) if str(it.get('SubDownloadsCnt') or '').isdigit() else 0
            seq_score = max(SequenceMatcher(None, release.lower()[:200], s.lower()[:200]).ratio()
                            for s in (fname, rname) if s) if release else 0.0
            tok_score = _release_token_overlap(release, combined)
            rel_score = max(seq_score, tok_score)
            cand_distinct = _distinctive_release_tokens(combined, title_words)
            shared_distinct = rel_distinct & cand_distinct
            # Require a genuine release-group / distinctive-token match — never guess a generic
            # title-only IMDb subtitle (like "anglais.srt | Titanic (1997)") whose timing may be PAL.
            strong_rel = bool(shared_distinct and rel_score >= 0.48) or (seq_score >= 0.78 and bool(rel_distinct) and not (rel_distinct - cand_distinct))
            if not strong_rel:
                continue
            scored.append(((0 if fps_match else 1, -len(shared_distinct), -rel_score, -dl_cnt), 'Release-matched captions', it))

        scored.sort(key=lambda row: row[0])
        for _, label, it in scored[:2]:
            srt = _download_item(it)
            if srt:
                return srt, label
    except Exception:
        return None, None
    finally:
        if session is not None:
            session.close()
    return None, None


def fetch_auto_stream_srt(player, stream_url, control, stream_info=None, request=None, cancelled=None):
    """Non-interactive subtitle lookup strictly for automatic CleanCut timing alignment.

    Prefers binary file-hash matches ([HASH MATCH]); falls back to high-similarity
    release/FPS matches only. Returns (srt_text, source_label) or (None, None).
    """
    try:
        meta = getattr(player, 'meta', None)
        episode_imdb = meta.get('episode_imdb', '') if isinstance(meta, dict) else ''
        expected = identity(player.media_type, player.imdb, getattr(player, 'season', None),
                            getattr(player, 'episode', None), episode_imdb)
        language = language_code(control.setting('family.subtitle_language') or 'en')
    except Exception:
        return None, None

    release = unquote(os.path.basename(urlsplit(stream_url.split('|', 1)[0]).path))[:250]
    moviehash = stream_info.get('moviehash') if isinstance(stream_info, dict) else None
    video_size = stream_info.get('size') if isinstance(stream_info, dict) else None
    stream_fps = stream_info.get('fps') if isinstance(stream_info, dict) else None
    cancel_fn = cancelled or (lambda: control.monitor.abortRequested() is True)
    version = str(control.getUmbrellaVersion() or '1.0')

    # 1. Official OpenSubtitles REST API when full login credentials are configured
    has_os_creds = all(str(control.setting(k) or '').strip() for k in (
        'family.subtitle_api_key', 'opensubsusername', 'opensubspassword'))
    if has_os_creds:
        client = None
        try:
            client = Client(control.setting('family.subtitle_api_key'), control.setting('opensubsusername'),
                            control.setting('opensubspassword'), version,
                            request=request, cancelled=cancel_fn, wait=control.monitor.waitForAbort)
            rows = client.search(expected, language, release, moviehash=moviehash) if moviehash else client.search(expected, language, release)
            chosen = next((r for r in rows if r.get('hash_match')), None)
            label = 'Hash-matched captions'
            if chosen is None and rows and rows[0].get('score', 0.0) >= 0.60:
                chosen = rows[0]
                label = 'Release-matched captions'
            if chosen is not None:
                srt_text, _ = client.download_srt(chosen)
                if srt_text and '-->' in srt_text:
                    return srt_text, label
        except Exception:
            pass
        finally:
            if client is not None:
                client.close()

    # 2. Zero-account rest.opensubtitles.org (exact binary moviehash + strict release-group match)
    title_hint = '%s %s' % (getattr(player, 'title', '') or getattr(player, 'name', '') or '', getattr(player, 'year', '') or '')
    srt_text, label = _fetch_rest_opensubtitles_auto_srt(
        expected, language, release, stream_info=stream_info, request=request, cancelled=cancel_fn, title_hint=title_hint)
    if srt_text and '-->' in srt_text:
        return srt_text, label

    # 3. Zero-account Public OpenSubtitles v3 Stremio fallback
    pclient = None
    try:
        pclient = PublicClient(version, request=request, cancelled=cancel_fn, wait=control.monitor.waitForAbort)
        rows = pclient.search(expected, language, release, moviehash=moviehash,
                              video_size=video_size, stream_fps=stream_fps)
        chosen = next((r for r in rows if r.get('hash_match')), None)
        label = 'Hash-matched captions'
        if chosen is None and rows:
            for r in rows:
                if r.get('score', 0.0) >= 0.60 and (not stream_fps or not r.get('fps') or r.get('fps_match')):
                    chosen = r
                    label = 'Release-matched captions'
                    break
        if chosen is not None:
            srt_text, _ = pclient.download_srt(chosen)
            if srt_text and '-->' in srt_text:
                return srt_text, label
    except Exception:
        pass
    finally:
        if pclient is not None:
            pclient.close()

    return None, None


def fetch_canonical_cc_srt(player, stream_url, control, stream_info=None, request=None, cancelled=None):
    """Fetch a high-confidence canonical English SRT strictly for CleanCut sanitized CC masking.

    Never used to alter filter timestamps; callers must cross-check alignment against CleanCut's
    dialogue anchors before attaching the sanitized track to Kodi.
    """
    try:
        meta = getattr(player, 'meta', None)
        episode_imdb = meta.get('episode_imdb', '') if isinstance(meta, dict) else ''
        expected = identity(player.media_type, player.imdb, getattr(player, 'season', None),
                            getattr(player, 'episode', None), episode_imdb)
        language = language_code(control.setting('family.subtitle_language') or 'en')
    except Exception:
        return None, None

    iso3_map = {'en': 'eng', 'es': 'spa', 'fr': 'fre', 'de': 'ger', 'it': 'ita', 'pt': 'por', 'nl': 'dut', 'pl': 'pol', 'ru': 'rus'}
    base_lang = language.split('-')[0]
    iso3 = iso3_map.get(base_lang, base_lang if len(base_lang) == 3 else 'eng')
    release = unquote(os.path.basename(urlsplit(stream_url.split('|', 1)[0]).path))[:250]
    stream_fps = stream_info.get('fps') if isinstance(stream_info, dict) else None
    stream_dur = stream_info.get('duration') if isinstance(stream_info, dict) else None
    cancel_fn = cancelled or (lambda: control.monitor.abortRequested() is True)

    session = None
    if request is None:
        from requests import Session
        session = Session()
        session.trust_env = False
        request = session.request

    def _get_bytes(url, allowed_hosts, timeout=(3.5, 8.0)):
        if cancel_fn():
            return None
        checked = safe_url(url, allowed_hosts)
        resp = None
        try:
            resp = request('GET', checked, headers={'User-Agent': REST_USER_AGENT, 'Accept': '*/*'},
                           timeout=timeout, stream=True, allow_redirects=False)
            if resp.status_code != 200:
                return None
            chunks, total = [], 0
            for chunk in resp.iter_content(chunk_size=16384):
                if cancel_fn():
                    return None
                total += len(chunk)
                if total > MAX_BYTES:
                    return None
                chunks.append(chunk)
            return b''.join(chunks)
        except Exception:
            return None
        finally:
            if resp is not None:
                resp.close()

    try:
        digits = str(imdb_number(expected['imdb'])).zfill(7)
        if expected['type'] == 'episode':
            iurl = 'https://rest.opensubtitles.org/search/episode-%d/imdbid-%s/season-%d/sublanguageid-%s' % (
                int(expected['episode']), digits, int(expected['season']), iso3)
        else:
            iurl = 'https://rest.opensubtitles.org/search/imdbid-%s/sublanguageid-%s' % (digits, iso3)
        body = _get_bytes(iurl, REST_SEARCH_HOSTS)
        if not body:
            return None, None
        items = json.loads(body.decode('utf-8'))
        if not isinstance(items, list) or not items:
            return None, None

        stream_alt_cuts = {m.lower() for m in _ALT_CUT_RE.findall(release or '')}
        scored = []
        for it in items:
            if not isinstance(it, dict) or str(it.get('SubFormat') or '').lower() != 'srt':
                continue
            if str(it.get('SubActualCD') or '1') != '1':
                continue
            fname = str(it.get('SubFileName') or '')
            rname = str(it.get('MovieReleaseName') or '')
            combined = '%s %s' % (fname, rname)
            if re.search(r'(?i)(?:^|[ ._-])(?:cd|disc|disk)[ ._-]*\d', fname):
                continue
            if expected['type'] == 'episode':
                try:
                    if (episode_number(it.get('SeriesSeason')) != expected['season'] or
                            episode_number(it.get('SeriesEpisode'), 1) != expected['episode']):
                        continue
                except FilterError:
                    continue
            if {m.lower() for m in _ALT_CUT_RE.findall(combined)} != stream_alt_cuts:
                continue
            if _FOREIGN_SUB_RE.search(combined):
                continue
            if not str(it.get('SubDownloadLink') or '').startswith('https://'):
                continue
            last_ts = _parse_hms_approx(it.get('SubLastTS'))
            if stream_dur and last_ts and (last_ts < stream_dur * 0.60 or last_ts > stream_dur + 360):
                continue
            raw_fps = str(it.get('MovieFPS') or '').strip()
            try:
                cand_fps = float(raw_fps) if raw_fps and float(raw_fps) > 10.0 else None
            except ValueError:
                cand_fps = None
            fps_match = bool(stream_fps and cand_fps and abs(cand_fps - float(stream_fps)) <= 0.15)
            fps_conflict = bool(stream_fps and cand_fps and abs(cand_fps - float(stream_fps)) > 0.4)
            if fps_conflict:
                continue
            std_fps = bool(cand_fps and (23.9 <= cand_fps <= 24.1))
            dl_cnt = int(it.get('SubDownloadsCnt') or 0) if str(it.get('SubDownloadsCnt') or '').isdigit() else 0
            if not (fps_match or (not stream_fps and std_fps)):
                continue
            if dl_cnt < 500:
                continue
            # Rank canonical Blu-ray/WEB-DL captions strictly by FPS match + community download count
            scored.append(((0 if fps_match else 1, 0 if std_fps else 1, -dl_cnt), fname or rname, it))

        scored.sort(key=lambda row: row[0])
        for _, label, it in scored[:2]:
            dl_url = str(it.get('SubDownloadLink') or '').strip()
            raw = _get_bytes(dl_url, PUBLIC_DOWNLOAD_HOSTS, timeout=(3.5, 10.0))
            if not raw:
                continue
            if raw[:2] == b'\x1f\x8b':
                try:
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                        raw = gz.read(MAX_BYTES + 1)
                    if len(raw) > MAX_BYTES:
                        continue
                except Exception:
                    continue
            try:
                text = raw.decode('utf-8-sig')
            except UnicodeError:
                text = raw.decode('cp1252', 'replace')
            try:
                cleaned = _clean_public_srt(text)
            except FilterError:
                continue
            if cleaned and '-->' in cleaned:
                return cleaned, clean_text(label)
    except Exception:
        return None, None
    finally:
        if session is not None:
            session.close()
    return None, None


def retrieve_public(player, stream_url, control, stream_info=None):
    """Zero-account public Auto-CC retrieval (movies & exact TV episodes; no API key required)."""
    meta = getattr(player, 'meta', None)
    episode_imdb = meta.get('episode_imdb', '') if isinstance(meta, dict) else ''
    expected = identity(player.media_type, player.imdb, getattr(player, 'season', None),
                        getattr(player, 'episode', None), episode_imdb)
    language = language_code(control.setting('family.subtitle_language') or 'en')
    words = control.setting('family.words')
    if not str(words or '').strip():
        raise FilterError('Configure the words to silence before using Auto-CC')
    release = unquote(os.path.basename(urlsplit(stream_url.split('|', 1)[0]).path))[:250]
    moviehash = stream_info.get('moviehash') if isinstance(stream_info, dict) else None
    video_size = stream_info.get('size') if isinstance(stream_info, dict) else None
    stream_fps = stream_info.get('fps') if isinstance(stream_info, dict) else None
    progress = control.progressDialog
    client = PublicClient(control.getUmbrellaVersion(),
                          cancelled=lambda: control.monitor.abortRequested() or progress.iscanceled(),
                          wait=control.monitor.waitForAbort)
    try:
        progress.create('Auto-CC word filter', 'Finding matching closed captions...')
        try:
            rows = client.search(expected, language, release, moviehash=moviehash,
                                 video_size=video_size, stream_fps=stream_fps)
        finally:
            progress.close()
        if not rows:
            raise FilterError('No automatic captions found for this title')
        labels = []
        for row in rows:
            tags = []
            if row.get('hash_match'):
                tags.append('[HASH MATCH]')
            if row.get('fps'):
                tags.append('[%.3gfps%s]' % (row['fps'], ' MATCH' if row.get('fps_match') else ''))
            prefix = (' '.join(tags) + ' ') if tags else ''
            labels.append('%s%s | %s' % (prefix, row['metadata']['edition'], row['metadata']['filename']))
        selected = control.dialog.select('Choose closed captions (Auto-CC)', labels)
        if type(selected) is not int or selected < 0 or selected >= len(rows):
            raise SubtitleCancelled('Auto-CC caption selection cancelled')
        progress.create('Auto-CC word filter', 'Downloading and scanning captions...')
        try:
            return client.download(rows[selected], words)
        finally:
            progress.close()
    finally:
        client.close()
