"""Provider-independent Title/Episode Identity Resolution (TMDB + IMDb) and
Bounded Evidence Retrieval (User assets, Public Time-Aligned Subtitles, Web Search).

Pure Python stdlib only — never scraps restricted media or circumvents DRM.
"""
import gzip
import hashlib
import io
import json
import os
import re
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from guide_schema import (
    format_hms,
    now_iso,
    sanitize_clinical_text,
)
from language_detector import _SUBTITLE_AD_RE, parse_subtitle_cues

USER_AGENT = 'UmbrellaFamilyFilterStudio/2.0'
OPENSUBTITLES_REST_UA = 'TemporaryUserAgent'
MAX_SUBTITLE_BYTES = 2 * 1024 * 1024
ALLOWED_SUB_HOSTS = frozenset((
    'opensubtitles-v3.strem.io',
    'subs5.strem.io',
    'dl.opensubtitles.org',
    'rest.opensubtitles.org',
))
ISO2_TO_ISO3 = {
    'en': 'eng', 'es': 'spa', 'fr': 'fre', 'de': 'ger', 'it': 'ita',
    'pt': 'por', 'nl': 'dut', 'ru': 'rus', 'ja': 'jpn', 'ko': 'kor', 'zh': 'chi',
}


def _http_get_json(url, headers=None, timeout=6.0, max_bytes=524288):
    hdrs = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    if headers:
        hdrs.update(headers)
    req = Request(url, headers=hdrs)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(max_bytes).decode('utf-8', 'ignore'))


def _http_get_text_allowed(url, allowed_hosts, timeout=8.0, max_bytes=MAX_SUBTITLE_BYTES, user_agent=None):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or (parsed.hostname or '').lower() not in allowed_hosts:
        raise ValueError('Disallowed subtitle host: %s' % parsed.hostname)
    req = Request(url, headers={'User-Agent': user_agent or USER_AGENT, 'Accept': '*/*'})
    with urlopen(req, timeout=timeout) as resp:
        final_host = (urlsplit(resp.geturl()).hostname or '').lower()
        if final_host not in allowed_hosts:
            raise ValueError('Redirected to disallowed subtitle host: %s' % final_host)
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError('Subtitle download exceeded 2 MiB safety limit')
    if raw[:2] == b'\x1f\x8b':
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            raw = gz.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError('Decompressed subtitle exceeded 2 MiB safety limit')
    if raw.lstrip().startswith(b'<') and b'<html' in raw[:512].lower():
        raise ValueError('Subtitle endpoint returned HTML instead of subtitle text')
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('cp1252', 'replace')


def _sha256_short(text):
    return hashlib.sha256(str(text or '').encode('utf-8', 'ignore')).hexdigest()[:24]


# --- Stage A: Title & Episode Identity Resolution (TMDB optional + IMDb fallback) ---
def imdb_autocomplete(query):
    cleaned = re.sub(r'[^a-zA-Z0-9 ]+', ' ', str(query or '')).strip().lower()
    if len(cleaned) < 2:
        return []
    url = 'https://v3.sg.media-imdb.com/suggestion/%s/%s.json' % (cleaned[0], quote(cleaned[:60]))
    data = _http_get_json(url, timeout=4.5)
    out = []
    for row in (data.get('d') or [])[:12]:
        rid = str(row.get('id') or '')
        if not re.fullmatch(r'tt\d{7,10}', rid):
            continue
        qid = str(row.get('qid') or '').lower()
        media_type = 'episode' if ('tv' in qid and 'movie' not in qid) else 'movie'
        out.append({
            'id': rid,
            'imdb': rid,
            'tmdbId': None,
            'title': str(row.get('l') or '')[:140],
            'releaseYear': row.get('y'),
            'kind': qid or 'title',
            'type': media_type,
            'runtimeSeconds': None,
        })
    return out


def tmdb_lookup(title=None, media_type='movie', release_year=None, imdb_id=None,
                season_number=None, episode_number=None, api_key=None):
    """Resolve authoritative movie or TV episode metadata (including runtime!) via TMDB v3 API."""
    key = (api_key or os.environ.get('TMDB_API_KEY') or '').strip()
    if not key:
        return None

    def _tmdb_get(path, params=None):
        q = dict(params or {})
        q['api_key'] = key
        return _http_get_json('https://api.themoviedb.org/3' + path + '?' + urlencode(q), timeout=6.0)

    tmdb_id = None
    candidates = []

    if imdb_id and re.fullmatch(r'tt\d{7,10}', str(imdb_id).strip().lower()):
        found = _tmdb_get('/find/' + str(imdb_id).strip().lower(), {'external_source': 'imdb_id'})
        if media_type == 'movie' and found.get('movie_results'):
            tmdb_id = found['movie_results'][0]['id']
        elif media_type == 'episode' and found.get('tv_results'):
            tmdb_id = found['tv_results'][0]['id']
        elif media_type == 'episode' and found.get('tv_episode_results'):
            ep_hit = found['tv_episode_results'][0]
            tmdb_id = ep_hit.get('show_id')
            season_number = season_number if season_number is not None else ep_hit.get('season_number')
            episode_number = episode_number if episode_number is not None else ep_hit.get('episode_number')

    if tmdb_id is None and title:
        endpoint = '/search/tv' if media_type == 'episode' else '/search/movie'
        params = {'query': str(title).strip()}
        if release_year:
            params['first_air_date_year' if media_type == 'episode' else 'year'] = int(release_year)
        res = _tmdb_get(endpoint, params)
        hits = res.get('results') or []
        for h in hits[:8]:
            date_str = h.get('first_air_date' if media_type == 'episode' else 'release_date') or ''
            yr = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
            candidates.append({
                'tmdbId': h.get('id'),
                'title': h.get('name' if media_type == 'episode' else 'title') or '',
                'releaseYear': yr,
                'type': media_type,
                'overview': sanitize_clinical_text(h.get('overview') or '', 180),
            })
        if not candidates:
            return {'status': 'not_found', 'candidates': []}
        # Check ambiguity: if no year specified and multiple exact-title remakes exist!
        norm_q = re.sub(r'[^a-z0-9]+', '', str(title).lower())
        exact_hits = [c for c in candidates if re.sub(r'[^a-z0-9]+', '', c['title'].lower()) == norm_q]
        if len(exact_hits) > 1 and not release_year:
            return {'status': 'ambiguous', 'candidates': exact_hits[:6]}
        tmdb_id = (exact_hits[0] if exact_hits else candidates[0])['tmdbId']

    if tmdb_id is None:
        return None

    if media_type == 'movie':
        detail = _tmdb_get('/movie/%d' % int(tmdb_id), {'append_to_response': 'external_ids,release_dates'})
        imdb_resolved = (detail.get('imdb_id') or (detail.get('external_ids') or {}).get('imdb_id') or imdb_id or '').lower()
        date_str = detail.get('release_date') or ''
        yr = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else release_year
        runtime_min = detail.get('runtime')
        genres = [
            sanitize_clinical_text(g.get('name') or '', 40)
            for g in (detail.get('genres') or [])
            if isinstance(g, dict) and g.get('name')
        ][:6]
        cert = None
        for rd_entry in ((detail.get('release_dates') or {}).get('results') or []):
            if str(rd_entry.get('iso_3166_1') or '').upper() == 'US':
                for rel in (rd_entry.get('release_dates') or []):
                    c = str(rel.get('certification') or '').strip()
                    if c:
                        cert = c[:20]
                        break
            if cert:
                break
        return {
            'status': 'resolved',
            'media': {
                'id': imdb_resolved or ('tmdb:movie:%d' % int(tmdb_id)),
                'imdb': imdb_resolved or None,
                'tmdbId': int(tmdb_id),
                'type': 'movie',
                'title': detail.get('title') or title or '',
                'releaseYear': yr,
                'seasonNumber': None,
                'episodeNumber': None,
                'episodeTitle': None,
                'runtimeSeconds': int(runtime_min) * 60 if runtime_min else None,
                'language': detail.get('original_language') or 'en',
                'genres': genres,
                'certification': cert,
            },
            'overview': sanitize_clinical_text(detail.get('overview') or '', 400),
            'provider': 'tmdb',
        }

    # TV Episode resolution (explicit season/episode required!)
    show = _tmdb_get('/tv/%d' % int(tmdb_id), {'append_to_response': 'external_ids,content_ratings'})
    show_imdb = ((show.get('external_ids') or {}).get('imdb_id') or imdb_id or '').lower()
    date_str = show.get('first_air_date') or ''
    yr = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else release_year
    show_genres = [
        sanitize_clinical_text(g.get('name') or '', 40)
        for g in (show.get('genres') or [])
        if isinstance(g, dict) and g.get('name')
    ][:6]
    tv_cert = None
    for cr in ((show.get('content_ratings') or {}).get('results') or []):
        if str(cr.get('iso_3166_1') or '').upper() == 'US' and str(cr.get('rating') or '').strip():
            tv_cert = str(cr['rating']).strip()[:20]
            break
    ep_title = None
    ep_runtime_sec = None
    ep_overview = ''
    if season_number is not None and episode_number is not None:
        ep = _tmdb_get('/tv/%d/season/%d/episode/%d' % (int(tmdb_id), int(season_number), int(episode_number)))
        ep_title = ep.get('name') or None
        if ep.get('runtime'):
            ep_runtime_sec = int(ep['runtime']) * 60
        ep_overview = sanitize_clinical_text(ep.get('overview') or '', 400)
    return {
        'status': 'resolved',
        'media': {
            'id': (show_imdb or ('tmdb:tv:%d' % int(tmdb_id))) + (
                (':s%02de%02d' % (int(season_number), int(episode_number)))
                if season_number is not None and episode_number is not None else ''
            ),
            'imdb': show_imdb or None,
            'tmdbId': int(tmdb_id),
            'type': 'episode',
            'title': show.get('name') or title or '',
            'releaseYear': yr,
            'seasonNumber': int(season_number) if season_number is not None else None,
            'episodeNumber': int(episode_number) if episode_number is not None else None,
            'episodeTitle': ep_title,
            'runtimeSeconds': ep_runtime_sec,
            'language': show.get('original_language') or 'en',
            'genres': show_genres,
            'certification': tv_cert,
        },
        'overview': ep_overview or sanitize_clinical_text(show.get('overview') or '', 400),
        'provider': 'tmdb',
    }


def resolve_media_identity(request, tmdb_api_key=None, fetcher_tmdb=None, fetcher_imdb=None):
    """Stage A: Resolve canonical title, release year, edition, and episode before invoking any LLM.

    Never silently picks an ambiguous remake or wrong episode.
    """
    media_type = str(request.get('mediaType') or request.get('media_type') or 'movie').strip().lower()
    if media_type not in ('movie', 'episode'):
        raise ValueError('mediaType must be "movie" or "episode"')
    title = str(request.get('title') or '').strip()
    release_year = request.get('releaseYear')
    if release_year in (None, ''):
        release_year = request.get('year')
    release_year = int(release_year) if release_year not in (None, '') else None
    imdb_raw = str(request.get('mediaId') or request.get('imdb') or '').strip().lower()
    imdb_id = imdb_raw if re.fullmatch(r'tt\d{7,10}', imdb_raw) else None

    season_num = request.get('seasonNumber')
    if season_num in (None, ''):
        season_num = request.get('season')
    episode_num = request.get('episodeNumber')
    if episode_num in (None, ''):
        episode_num = request.get('episode')
    episode_title = str(request.get('episodeTitle') or '').strip() or None

    if media_type == 'episode':
        if season_num in (None, '') or episode_num in (None, ''):
            raise ValueError('seasonNumber and episodeNumber are required for an episode')
        season_num = int(season_num)
        episode_num = int(episode_num)
    else:
        season_num, episode_num = None, None

    edition = str(request.get('edition') or '').strip() or None
    runtime_sec = request.get('runtimeSeconds')
    runtime_sec = int(runtime_sec) if runtime_sec not in (None, '') else None
    language = str(request.get('language') or 'en').strip().lower()[:16] or 'en'

    if not title and not imdb_id:
        raise ValueError('Either title or mediaId (IMDb ID) is required')

    limitations = []
    overview = ''
    resolved_media = None

    # 1. Try TMDB first if key is available (authoritative runtimes + episode titles!)
    try:
        tmdb_fn = fetcher_tmdb or tmdb_lookup
        t_res = tmdb_fn(
            title=title, media_type=media_type, release_year=release_year, imdb_id=imdb_id,
            season_number=season_num, episode_number=episode_num, api_key=tmdb_api_key,
        )
        if t_res:
            if t_res.get('status') == 'ambiguous':
                return {
                    'status': 'ambiguous',
                    'message': 'Multiple titles match "%s". Specify releaseYear or select the exact IMDb/TMDB match.' % title,
                    'candidates': t_res.get('candidates') or [],
                }
            if t_res.get('status') == 'resolved':
                resolved_media = dict(t_res['media'])
                overview = t_res.get('overview') or ''
    except Exception:
        limitations.append('TMDB metadata lookup unavailable; falling back to IMDb/request identity.')

    # 2. Fall back to IMDb autocomplete if not yet resolved (and no explicit IMDb ID supplied)
    if resolved_media is None and not imdb_id and title:
        try:
            imdb_fn = fetcher_imdb or imdb_autocomplete
            hits = imdb_fn(title)
            type_hits = [h for h in hits if h.get('type') == media_type] or hits
            norm_q = re.sub(r'[^a-z0-9]+', '', title.lower())
            exact = [h for h in type_hits if re.sub(r'[^a-z0-9]+', '', str(h.get('title', '')).lower()) == norm_q]
            if release_year is not None:
                year_exact = [h for h in exact if h.get('releaseYear') == release_year]
                if year_exact:
                    exact = year_exact
            if len(exact) > 1 and release_year is None:
                return {
                    'status': 'ambiguous',
                    'message': 'Multiple releases share the title "%s". Please specify the release year or IMDb ID.' % title,
                    'candidates': exact[:6],
                }
            chosen = exact[0] if exact else (type_hits[0] if type_hits else None)
            if chosen:
                imdb_id = chosen['imdb']
                title = chosen['title'] or title
                release_year = chosen.get('releaseYear') or release_year
        except Exception:
            limitations.append('IMDb title search unavailable; using caller-provided metadata.')

    if resolved_media is None:
        canonical_id = imdb_id or ('title:' + re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-'))
        if media_type == 'episode':
            canonical_id += ':s%02de%02d' % (season_num, episode_num)
        resolved_media = {
            'id': canonical_id,
            'imdb': imdb_id,
            'tmdbId': None,
            'type': media_type,
            'title': title or imdb_id,
            'releaseYear': release_year,
            'seasonNumber': season_num,
            'episodeNumber': episode_num,
            'episodeTitle': episode_title,
            'runtimeSeconds': runtime_sec,
            'language': language,
            'genres': [],
            'certification': None,
        }
    else:
        # Caller-specified runtime, edition, episodeTitle override missing values
        if runtime_sec:
            resolved_media['runtimeSeconds'] = runtime_sec
        if episode_title and not resolved_media.get('episodeTitle'):
            resolved_media['episodeTitle'] = episode_title
        if language:
            resolved_media['language'] = language

    resolved_media['edition'] = edition
    if not resolved_media.get('edition'):
        limitations.append('Playback edition was not specified; timestamps may differ across theatrical, extended, or streaming cuts.')
    if not resolved_media.get('runtimeSeconds'):
        limitations.append('Exact playback runtime was not provided; upper timestamp bounds could not be strictly checked against edition length.')
    if media_type == 'episode' and season_num == 0:
        limitations.append('Special episode (Season 0): regional numbering and recap/intro lengths vary across streaming services.')

    return {
        'status': 'resolved',
        'media': resolved_media,
        'overview': overview,
        'limitations': limitations,
    }


# --- Stage B: Public Time-Aligned Subtitle Retrieval (OpenSubtitles REST + Stremio fallback) ---
def _parse_hms_approx(text):
    m = re.match(r'^(\d{1,2}):(\d{2}):(\d{2})', str(text or '').strip())
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def _fetch_opensubtitles_rest(imdb_clean, media_type='movie', season=None, episode=None,
                              language='en', runtime_seconds=None):
    """Query rest.opensubtitles.org (public, zero account required) and download the best single-CD SRT."""
    imdb_digits = imdb_clean[2:]  # strip 'tt'
    iso3 = ISO2_TO_ISO3.get((language or 'en').lower()[:2], 'eng')
    if media_type == 'episode':
        if season is None or episode is None:
            return None
        # Parameters MUST be in alphabetical order for rest.opensubtitles.org
        url = 'https://rest.opensubtitles.org/search/episode-%d/imdbid-%s/season-%d/sublanguageid-%s' % (
            int(episode), imdb_digits, int(season), iso3,
        )
    else:
        url = 'https://rest.opensubtitles.org/search/imdbid-%s/sublanguageid-%s' % (imdb_digits, iso3)

    items = _http_get_json(url, headers={'User-Agent': OPENSUBTITLES_REST_UA}, timeout=10.0, max_bytes=1024 * 1024)
    if not isinstance(items, list) or not items:
        return None

    candidates = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if str(it.get('SubFormat') or '').lower() != 'srt':
            continue
        if str(it.get('SubActualCD') or '1') != '1':
            continue
        dl = str(it.get('SubDownloadLink') or '').strip()
        if not dl.startswith('https://'):
            continue
        candidates.append(it)
    if not candidates:
        return None

    def _rank(it):
        dl_cnt = int(it.get('SubDownloadsCnt') or 0) if str(it.get('SubDownloadsCnt') or '').isdigit() else 0
        fps = str(it.get('MovieFPS') or '')
        fps_ok = 0 if ('23.976' in fps or '23.98' in fps or fps.startswith('24')) else 1
        rt_penalty = 0
        last_ts = _parse_hms_approx(it.get('SubLastTS'))
        if runtime_seconds and last_ts:
            if last_ts < int(runtime_seconds * 0.55) or last_ts > int(runtime_seconds + 360):
                rt_penalty = 2
            elif abs(runtime_seconds - last_ts) > 1200:
                rt_penalty = 1
        return (rt_penalty, fps_ok, -dl_cnt)

    candidates.sort(key=_rank)
    for it in candidates[:4]:
        dl_url = str(it.get('SubDownloadLink') or '').strip()
        try:
            text = _http_get_text_allowed(
                dl_url, ALLOWED_SUB_HOSTS, timeout=10.0, user_agent=OPENSUBTITLES_REST_UA,
            )
            if '-->' in text:
                return {
                    'text': text,
                    'url': dl_url,
                    'filename': str(it.get('SubFileName') or it.get('IDSubtitleFile') or 'public.srt'),
                    'language': (language or 'en').lower()[:2],
                    'fps': it.get('MovieFPS'),
                }
        except Exception:
            continue
    return None


def fetch_public_subtitle(imdb_id, media_type='movie', season=None, episode=None,
                          language='en', runtime_seconds=None):
    """Fetch a public time-aligned SRT subtitle by IMDb ID (zero account required).

    Tries rest.opensubtitles.org -> dl.opensubtitles.org first, then falls back to
    opensubtitles-v3.strem.io if needed.
    Returns dict {text, url, filename, language, fps} or None if unavailable.
    """
    if not imdb_id or not re.fullmatch(r'tt\d{7,10}', str(imdb_id).lower()):
        return None
    imdb_clean = str(imdb_id).lower()

    # 1. Primary: OpenSubtitles public REST -> dl.opensubtitles.org (.gz SRT)
    try:
        res = _fetch_opensubtitles_rest(
            imdb_clean, media_type=media_type, season=season, episode=episode,
            language=language, runtime_seconds=runtime_seconds,
        )
        if res:
            return res
    except Exception:
        pass

    # 2. Secondary fallback: Stremio OpenSubtitles v3 addon catalog
    if media_type == 'episode':
        if season is None or episode is None:
            return None
        path = '/subtitles/series/%s:%d:%d.json' % (imdb_clean, int(season), int(episode))
    else:
        path = '/subtitles/movie/%s.json' % imdb_clean

    catalog_url = 'https://opensubtitles-v3.strem.io' + path
    data = _http_get_json(catalog_url, timeout=6.0)
    subs = data.get('subtitles') if isinstance(data, dict) else None
    if not isinstance(subs, list) or not subs:
        return None

    iso3 = ISO2_TO_ISO3.get((language or 'en').lower()[:2], 'eng')
    candidates = [
        s for s in subs
        if isinstance(s, dict) and str(s.get('lang') or '').lower() in (iso3, (language or 'en').lower()[:2])
        and str(s.get('url') or '').startswith('https://')
    ]
    if not candidates:
        return None

    def _rank(item):
        url = str(item.get('url') or '')
        fps = str(item.get('fps') or item.get('fpsMilli') or '')
        return (
            0 if 'dl.opensubtitles.org' in url else 1,
            0 if '23.976' in fps or '23.98' in fps or '24' in fps else 1,
        )

    candidates.sort(key=_rank)
    for item in candidates[:3]:
        sub_url = str(item.get('url') or '')
        try:
            text = _http_get_text_allowed(sub_url, ALLOWED_SUB_HOSTS, timeout=8.0)
            if '-->' in text:
                return {
                    'text': text,
                    'url': sub_url,
                    'filename': str(item.get('subtitleFileName') or item.get('id') or 'public.srt'),
                    'language': (language or 'en').lower()[:2],
                    'fps': item.get('fps') or item.get('fpsMilli'),
                }
        except Exception:
            continue
    return None


def gather_evidence(
    media,
    evidence_assets=None,
    fetch_subtitles=True,
    web_search_fn=None,
    subtitle_fetcher=None,
    overview='',
):
    """Stage B: Collect bounded, deduplicated, provenance-tagged EvidenceSource records.

    Returns dict:
        sources: list of EvidenceSource dicts (ordered strongest -> weakest)
        subtitleRecords: list of {sourceId, text, editionMatch, language}
        evidenceTexts: dict {sourceId: full_untrusted_text_for_llm}
        limitations: list of explicit coverage/retrieval limitation notes
        dialogueCoverage: verified_transcript | public_subtitle_unverified | partial | unavailable
    """
    sources = []
    subtitle_records = []
    evidence_texts = {}
    limitations = []
    seen_hashes = set()

    def _build_source_summary(source_class, source_type, text):
        if source_class == 'time_aligned_captions' and '-->' in str(text or ''):
            parsed = parse_subtitle_cues(text)
            cues = [c for c in parsed['cues'] if not _SUBTITLE_AD_RE.search(c.get('text', ''))]
            if cues:
                first_t = format_hms(int(cues[0]['startSeconds']))
                last_t = format_hms(int(cues[-1]['endSeconds']))
                origin = 'authorized transcript' if source_type == 'authorized_transcript' else 'time-aligned subtitle track'
                return (
                    '%s containing %d timed dialogue cues spanning %s–%s. '
                    'Individual flagged lines are shown above in the Matched Dialogue Excerpt.'
                    % (origin[0].upper() + origin[1:], len(cues), first_t, last_t)
                )
        return sanitize_clinical_text(str(text or '')[:600], 600)

    def _add_source(source_class, source_type, title, text, url=None,
                    edition_match='unknown', supports='content', timecodes=False):
        content_hash = _sha256_short(text or title)
        if content_hash in seen_hashes:
            return None
        seen_hashes.add(content_hash)
        sid = 'src_%02d' % (len(sources) + 1)
        sources.append({
            'id': sid,
            'sourceClass': source_class,
            'sourceType': source_type,
            'title': sanitize_clinical_text(title, 160),
            'url': url,
            'accessedAt': now_iso(),
            'titleMatch': True,
            'editionMatch': edition_match,
            'supports': supports,
            'timecodesPresent': bool(timecodes),
            'summary': _build_source_summary(source_class, source_type, text),
            'contentHash': content_hash,
        })
        evidence_texts[sid] = str(text or '')[:40000]
        return sid

    dialogue_coverage = 'unavailable'

    # 1. User-supplied authorized assets (human guides, verified transcripts/captions, notes)
    for idx, asset in enumerate(evidence_assets or [], 1):
        if not isinstance(asset, dict):
            continue
        kind = str(asset.get('kind') or asset.get('type') or 'notes').strip().lower()
        text = str(asset.get('text') or asset.get('content') or '').strip()
        if not text:
            continue
        label = str(asset.get('title') or asset.get('filename') or ('User asset #%d' % idx))
        url = asset.get('url') or ('upload://asset-%d' % idx)
        ed_match = str(asset.get('editionMatch') or ('exact' if asset.get('verifiedEdition') else 'probable'))
        if kind in ('subtitle', 'subtitles', 'srt', 'vtt', 'captions', 'transcript'):
            sid = _add_source(
                'time_aligned_captions',
                'authorized_transcript' if ed_match == 'exact' else 'user_subtitles',
                label, text, url=url, edition_match=ed_match, supports='both', timecodes=('-->' in text),
            )
            if sid:
                subtitle_records.append({
                    'sourceId': sid,
                    'text': text,
                    'editionMatch': ed_match,
                    'language': str(asset.get('language') or media.get('language') or 'en')[:16],
                })
                dialogue_coverage = 'verified_transcript' if ed_match == 'exact' else 'public_subtitle_unverified'
        elif kind in ('human_guide', 'verified_guide', 'mcf', 'edl', 'skp'):
            _add_source(
                'human_reviewed_timing', kind, label, text, url=url,
                edition_match=ed_match, supports='both', timecodes=bool(re.search(r'\d{1,2}:\d{2}', text)),
            )
        else:
            has_tc = bool(re.search(r'\d{1,2}:\d{2}', text))
            _add_source(
                'published_timestamped_guide' if has_tc else 'official_advisory_or_review',
                kind, label, text, url=url, edition_match=ed_match,
                supports='both' if has_tc else 'content', timecodes=has_tc,
            )

    # 2. Public time-aligned subtitles (if none uploaded and enabled)
    if fetch_subtitles and not subtitle_records and media.get('imdb'):
        try:
            sub_fn = subtitle_fetcher or fetch_public_subtitle
            if subtitle_fetcher is None:
                sub = sub_fn(
                    media['imdb'],
                    media_type=media.get('type') or 'movie',
                    season=media.get('seasonNumber'),
                    episode=media.get('episodeNumber'),
                    language=media.get('language') or 'en',
                    runtime_seconds=media.get('runtimeSeconds'),
                )
            else:
                sub = sub_fn(
                    media['imdb'],
                    media_type=media.get('type') or 'movie',
                    season=media.get('seasonNumber'),
                    episode=media.get('episodeNumber'),
                    language=media.get('language') or 'en',
                )
            if sub and sub.get('text'):
                sid = _add_source(
                    'time_aligned_captions',
                    'public_subtitles',
                    'Public %s Subtitles (%s)' % ((sub.get('language') or 'en').upper(), sub.get('filename') or 'SRT'),
                    sub['text'],
                    url=sub.get('url') or 'public-sub://opensubtitles',
                    edition_match='probable',
                    supports='both',
                    timecodes=True,
                )
                if sid:
                    subtitle_records.append({
                        'sourceId': sid,
                        'text': sub['text'],
                        'editionMatch': 'probable',
                        'language': sub.get('language') or 'en',
                    })
                    dialogue_coverage = 'public_subtitle_unverified'
                    limitations.append(
                        'Dialogue timing and language counts come from public subtitles; cut/FPS and spoken-audio parity are not automatically verified.'
                    )
            else:
                limitations.append('No public time-aligned subtitles were found for this title/episode.')
        except Exception:
            limitations.append('Public subtitle retrieval failed or timed out; dialogue timing could not be fetched.')

    # 3. Web search / parental guide retrieval adapter (explicitly report if unavailable!)
    if web_search_fn is not None:
        try:
            web_hits = web_search_fn(media)
            if web_hits:
                for hit in web_hits[:8]:
                    if not isinstance(hit, dict) or not hit.get('text'):
                        continue
                    has_tc = bool(re.search(r'\b\d{1,2}:\d{2}(?::\d{2})?\b', hit['text']))
                    _add_source(
                        hit.get('sourceClass') or ('published_timestamped_guide' if has_tc else 'official_advisory_or_review'),
                        hit.get('sourceType') or 'web_parental_guide',
                        hit.get('title') or 'Web Parental Guide',
                        hit['text'],
                        url=hit.get('url'),
                        edition_match=hit.get('editionMatch') or 'unknown',
                        supports='both' if has_tc else 'content',
                        timecodes=has_tc,
                    )
            else:
                limitations.append('Web search returned no matching parental content guides for this exact title/episode.')
        except Exception as exc:
            limitations.append('Web search adapter unavailable (%s); public parental guides were not retrieved.' % sanitize_clinical_text(str(exc), 100))
    else:
        limitations.append('Web search is not enabled or configured; public parental guides were not queried online.')

    # 4. Overview metadata record (weakest class — context only, never timing!)
    if overview:
        _add_source(
            'plot_summary_or_knowledge',
            'metadata_overview',
            'Metadata Overview (%s)' % media.get('title', ''),
            overview,
            url='local://metadata-overview',
            edition_match='unknown',
            supports='content',
            timecodes=False,
        )

    return {
        'sources': sources,
        'subtitleRecords': subtitle_records,
        'evidenceTexts': evidence_texts,
        'limitations': limitations,
        'dialogueCoverage': dialogue_coverage,
    }
