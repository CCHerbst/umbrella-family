"""Thread-safe SQLite storage for Filter Studio (Railway Volume friendly).

Persists:
  - filter_sheets: Kodi-ready MCF/EDL/SKP filter versions
  - content_guides: Canonical AI Content Guides with provenance & language summaries
  - guide_revisions: Human corrections that survive guide regenerations
  - guide_jobs: Async background generation job tracking
"""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

from formats import (
    CATEGORY_DISPLAY_NAMES,
    INTENSITY_RANK,
    MAX_SECONDS,
    TITANIC_STARTER,
    TITANIC_TEEN_STARTER,
    VALID_ACTIONS,
    normalize_categories,
    normalize_intensity,
    parse_clock,
)
from guide_schema import (
    CONFIG_PRESETS,
    evaluate_row_enabled_for_config,
    normalize_config_rules,
)


def validate_sheet(payload):
    """Validate and normalize a filter sheet payload (supports age-group versions & multi-categories)."""
    if not isinstance(payload, dict):
        raise ValueError('JSON object required')
    title = str(payload.get('title') or '').strip()[:160]
    if not title:
        raise ValueError('Title is required')
    imdb = str(payload.get('imdb') or '').strip().lower()
    if not re.fullmatch(r'tt\d{7,10}', imdb):
        raise ValueError('Valid IMDb ID required (e.g. tt0120338)')
    media_type = str(payload.get('media_type') or 'movie').strip().lower()
    if media_type not in ('movie', 'episode'):
        raise ValueError('media_type must be movie or episode')
    year = payload.get('year')
    if year in (None, ''):
        year = None
    else:
        year = int(year)
        if not (1880 <= year <= 2100):
            raise ValueError('Year must be between 1880 and 2100')
    season = payload.get('season')
    episode = payload.get('episode')
    if media_type == 'episode':
        if season in (None, '') or episode in (None, ''):
            raise ValueError('Season and episode numbers are required for TV episodes')
        season, episode = int(season), int(episode)
        if season < 0 or season > 999 or episode < 1 or episode > 9999:
            raise ValueError('Invalid season or episode number')
    else:
        season, episode = None, None
    version_label = str(payload.get('version_label') or 'Standard').strip()[:80]
    edition = str(payload.get('edition') or 'Standard Release').strip()[:160]
    author = str(payload.get('author') or '').strip()[:120]
    notes = str(payload.get('notes') or '').strip()[:600]

    ref_raw = payload.get('reference_time')
    if ref_raw in (None, ''):
        reference_time = None
    else:
        reference_time = parse_clock(ref_raw, two_part_as_hm=False)
    reference_desc = str(payload.get('reference_desc') or '').strip()[:240]

    raw_segments = payload.get('segments')
    if not isinstance(raw_segments, list) or not raw_segments:
        raise ValueError('Add at least one time range segment')
    if len(raw_segments) > 2000:
        raise ValueError('Too many segments (maximum 2000)')

    segments = []
    for idx, row in enumerate(raw_segments, 1):
        if not isinstance(row, dict):
            raise ValueError('Segment %d must be an object' % idx)
        start = parse_clock(row.get('start'), two_part_as_hm=False)
        end = parse_clock(row.get('end'), two_part_as_hm=False)
        if end <= start or end > MAX_SECONDS:
            raise ValueError('Segment %d end time must be after start time' % idx)
        action = str(row.get('action') or 'skip').strip().lower()
        if action not in VALID_ACTIONS:
            raise ValueError('Segment %d action must be skip or mute' % idx)
        categories = normalize_categories(row.get('categories') or row.get('category') or 'other')
        intensity = normalize_intensity(row.get('intensity') or row.get('severity') or 'moderate')
        segments.append({
            'start': start,
            'end': end,
            'situation': str(row.get('situation') or '').strip()[:200],
            'reason': str(row.get('reason') or '').strip()[:400],
            'action': action,
            'categories': categories,
            'intensity': intensity,
            'enabled': bool(row.get('enabled', True)),
        })
    segments.sort(key=lambda s: (s['start'], s['end']))
    if not any(s['enabled'] for s in segments):
        raise ValueError('Enable at least one segment before saving')

    return {
        'title': title,
        'year': year,
        'imdb': imdb,
        'media_type': media_type,
        'season': season,
        'episode': episode,
        'version_label': version_label,
        'edition': edition,
        'author': author,
        'notes': notes,
        'reference_time': reference_time,
        'reference_desc': reference_desc,
        'anchor_srt': str(payload.get('anchor_srt') or '')[:262144],
        'segments': segments,
    }


class FilterStore:
    def __init__(self, db_path, seed_starter=True):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        if seed_starter:
            self._seed_if_empty()

    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=8.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

    def _init_db(self):
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS filter_sheets (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    year INTEGER,
                    imdb TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    season INTEGER,
                    episode INTEGER,
                    version_label TEXT NOT NULL DEFAULT 'Standard',
                    edition TEXT NOT NULL,
                    author TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    reference_time REAL,
                    reference_desc TEXT NOT NULL,
                    segments_json TEXT NOT NULL,
                    anchor_srt TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            ''')
            cols = {row['name'] for row in conn.execute('PRAGMA table_info(filter_sheets)').fetchall()}
            if 'version_label' not in cols:
                conn.execute("ALTER TABLE filter_sheets ADD COLUMN version_label TEXT NOT NULL DEFAULT 'Standard'")
            if 'anchor_srt' not in cols:
                conn.execute("ALTER TABLE filter_sheets ADD COLUMN anchor_srt TEXT NOT NULL DEFAULT ''")
            conn.execute('CREATE INDEX IF NOT EXISTS idx_sheets_imdb ON filter_sheets(imdb, media_type, season, episode)')

            # Canonical AI Content Guides table (cache keyed by canonical identity + edition + language + schema + rubric)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS content_guides (
                    id TEXT PRIMARY KEY,
                    cache_key TEXT UNIQUE NOT NULL,
                    imdb TEXT,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    release_year INTEGER,
                    season_number INTEGER,
                    episode_number INTEGER,
                    edition TEXT,
                    language TEXT NOT NULL DEFAULT 'en',
                    coverage TEXT NOT NULL,
                    dialogue_coverage TEXT NOT NULL DEFAULT 'unavailable',
                    guide_json TEXT NOT NULL,
                    raw_response_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_guides_imdb ON content_guides(imdb, media_type, season_number, episode_number)')

            # Human revisions per guide event (survive AI regenerations!)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS guide_revisions (
                    guide_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    patch_json TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    author TEXT NOT NULL DEFAULT 'Parent',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (guide_id, event_id)
                )
            ''')

            # Async background guide generation jobs
            conn.execute('''
                CREATE TABLE IF NOT EXISTS guide_jobs (
                    id TEXT PRIMARY KEY,
                    cache_key TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    stage_label TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    guide_id TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    candidates_json TEXT,
                    cancelled INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            ''')

            # Named viewer configurations per guide (e.g. Kids 8+, Teens 13+, Clean Language)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS guide_configs (
                    id TEXT PRIMARY KEY,
                    guide_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    preset TEXT NOT NULL DEFAULT 'custom',
                    rules_json TEXT NOT NULL DEFAULT '{}',
                    overrides_json TEXT NOT NULL DEFAULT '{}',
                    published_sheet_id TEXT,
                    published_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_guide_configs_guide ON guide_configs(guide_id)')

    def _seed_if_empty(self):
        with closing(self._connect()) as conn:
            count = conn.execute('SELECT COUNT(*) FROM filter_sheets').fetchone()[0]
        if count == 0:
            self.create(TITANIC_TEEN_STARTER)
            self.create(TITANIC_STARTER)

    # --- Filter Sheets CRUD (Kodi .mcf/.edl/.skp) ---
    @staticmethod
    def _merged_seconds(ranges):
        ordered = sorted((float(a), float(b)) for a, b in ranges if float(b) > float(a))
        if not ordered:
            return 0.0
        merged = [list(ordered[0])]
        for start, end in ordered[1:]:
            if start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return round(sum(end - start for start, end in merged), 1)

    def _row_to_dict(self, row, include_segments=True):
        raw_segments = json.loads(row['segments_json'])
        segments = []
        for s in raw_segments:
            item = dict(s)
            if 'categories' not in item:
                item['categories'] = normalize_categories(item.get('category') or 'other')
            if 'intensity' not in item:
                item['intensity'] = normalize_intensity(item.get('severity') or 'moderate')
            segments.append(item)
        enabled_segments = [s for s in segments if s.get('enabled', True)]
        enabled_count = len(enabled_segments)
        skip_segments = [s for s in enabled_segments if s.get('action') != 'mute']
        mute_segments = [s for s in enabled_segments if s.get('action') == 'mute']
        skip_count = len(skip_segments)
        mute_count = len(mute_segments)
        skip_seconds = self._merged_seconds([(s['start'], s['end']) for s in skip_segments])
        mute_seconds = self._merged_seconds([(s['start'], s['end']) for s in mute_segments])

        cat_counter = {}
        int_counter = {}
        ranks = []
        for s in enabled_segments:
            seen_labels = set()
            for cat in s.get('categories') or ['other']:
                label = CATEGORY_DISPLAY_NAMES.get(cat, str(cat).replace('_', ' ').title())
                if label not in seen_labels:
                    seen_labels.add(label)
                    cat_counter[label] = cat_counter.get(label, 0) + 1
            lvl = s.get('intensity') or 'moderate'
            int_counter[lvl] = int_counter.get(lvl, 0) + 1
            if lvl in INTENSITY_RANK:
                ranks.append((INTENSITY_RANK[lvl], lvl))
        category_counts = dict(sorted(cat_counter.items(), key=lambda kv: (-kv[1], kv[0])))
        intensity_counts = {
            lvl: int_counter[lvl]
            for lvl in ('severe', 'very_high', 'high', 'moderate', 'low')
            if int_counter.get(lvl)
        }
        max_intensity = max(ranks)[1] if ranks else ''
        min_intensity = min(ranks)[1] if ranks else ''
        sample_scenes = [
            {
                'start': float(s['start']),
                'end': float(s['end']),
                'action': 'mute' if s.get('action') == 'mute' else 'skip',
                'categories': [
                    CATEGORY_DISPLAY_NAMES.get(c, str(c).replace('_', ' ').title())
                    for c in (s.get('categories') or ['other'])[:3]
                ],
                'intensity': s.get('intensity') or 'moderate',
                'situation': str(s.get('situation') or '')[:90],
                'reason': str(s.get('reason') or '')[:120],
            }
            for s in sorted(enabled_segments, key=lambda x: (float(x['start']), float(x['end'])))[:18]
        ]

        anchor_srt = row['anchor_srt'] if 'anchor_srt' in row.keys() else ''
        out = {
            'id': row['id'],
            'title': row['title'],
            'year': row['year'],
            'imdb': row['imdb'],
            'media_type': row['media_type'],
            'season': row['season'],
            'episode': row['episode'],
            'version_label': row['version_label'],
            'edition': row['edition'],
            'author': row['author'],
            'notes': row['notes'],
            'reference_time': row['reference_time'],
            'reference_desc': row['reference_desc'],
            'has_reference': row['reference_time'] is not None,
            'has_anchors': bool(str(anchor_srt or '').strip()),
            'segment_count': enabled_count,
            'total_rows': len(segments),
            'skip_count': skip_count,
            'mute_count': mute_count,
            'skip_seconds': skip_seconds,
            'mute_seconds': mute_seconds,
            'category_counts': category_counts,
            'intensity_counts': intensity_counts,
            'max_intensity': max_intensity,
            'min_intensity': min_intensity,
            'sample_scenes': sample_scenes,
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'mcf_url': '/api/filters/%s.mcf' % row['id'],
            'edl_url': '/api/filters/%s.edl' % row['id'],
            'skp_url': '/api/filters/%s.skp' % row['id'],
            'anchors_url': '/api/filters/%s/anchors' % row['id'],
        }
        if include_segments:
            out['segments'] = segments
        return out

    def count(self):
        with closing(self._connect()) as conn:
            return int(conn.execute('SELECT COUNT(*) FROM filter_sheets').fetchone()[0])

    def list_sheets(self, imdb=None, media_type=None, season=None, episode=None, query=None):
        clauses, params = [], []
        if imdb:
            clauses.append('imdb = ?')
            params.append(str(imdb).strip().lower())
        if media_type in ('movie', 'episode'):
            clauses.append('media_type = ?')
            params.append(media_type)
        if media_type == 'episode' and season is not None and episode is not None:
            clauses.append('season = ? AND episode = ?')
            params.extend([int(season), int(episode)])
        if query:
            like = '%' + str(query).strip().lower() + '%'
            clauses.append('(LOWER(title) LIKE ? OR LOWER(imdb) LIKE ? OR LOWER(version_label) LIKE ? OR LOWER(edition) LIKE ? OR LOWER(notes) LIKE ?)')
            params.extend([like, like, like, like, like])
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        sql = 'SELECT * FROM filter_sheets' + where + ' ORDER BY updated_at DESC'
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_dict(row, include_segments=False) for row in rows]

    def get(self, sheet_id):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(sheet_id or '')):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT * FROM filter_sheets WHERE id = ?', (sheet_id,)).fetchone()
        return self._row_to_dict(row, include_segments=True) if row else None

    def find_matching_sheet(self, imdb, media_type='movie', version_label='', season=None, episode=None):
        """Find an existing filter sheet with the same title identity and version label (prevents duplicates)."""
        imdb_clean = str(imdb or '').strip().lower()
        mtype = str(media_type or 'movie').strip().lower()
        vlabel = str(version_label or '').strip().lower()
        if not re.fullmatch(r'tt\d{7,10}', imdb_clean) or not vlabel:
            return None
        with closing(self._connect()) as conn:
            if mtype == 'episode' and season is not None and episode is not None:
                row = conn.execute(
                    '''SELECT * FROM filter_sheets
                       WHERE LOWER(imdb) = ? AND media_type = ? AND season = ? AND episode = ?
                         AND LOWER(TRIM(version_label)) = ?
                       ORDER BY updated_at DESC LIMIT 1''',
                    (imdb_clean, mtype, int(season), int(episode), vlabel),
                ).fetchone()
            else:
                row = conn.execute(
                    '''SELECT * FROM filter_sheets
                       WHERE LOWER(imdb) = ? AND media_type = ?
                         AND LOWER(TRIM(version_label)) = ?
                       ORDER BY updated_at DESC LIMIT 1''',
                    (imdb_clean, mtype, vlabel),
                ).fetchone()
        return self._row_to_dict(row, include_segments=False) if row else None

    def create(self, payload):
        clean = validate_sheet(payload)
        sheet_id = uuid.uuid4().hex[:12]
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                INSERT INTO filter_sheets (
                    id, title, year, imdb, media_type, season, episode, version_label,
                    edition, author, notes, reference_time, reference_desc,
                    segments_json, anchor_srt, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                sheet_id, clean['title'], clean['year'], clean['imdb'], clean['media_type'],
                clean['season'], clean['episode'], clean['version_label'], clean['edition'],
                clean['author'], clean['notes'], clean['reference_time'], clean['reference_desc'],
                json.dumps(clean['segments']), clean['anchor_srt'], now, now,
            ))
        return self.get(sheet_id)

    def update(self, sheet_id, payload):
        if not self.get(sheet_id):
            return None
        clean = validate_sheet(payload)
        existing_anchors = self.get_sheet_anchors(sheet_id)
        new_anchors = clean['anchor_srt'] if ('anchor_srt' in payload and payload.get('anchor_srt') is not None) else existing_anchors
        if not new_anchors and existing_anchors and not payload.get('clear_anchors'):
            new_anchors = existing_anchors
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                UPDATE filter_sheets SET
                    title=?, year=?, imdb=?, media_type=?, season=?, episode=?, version_label=?,
                    edition=?, author=?, notes=?, reference_time=?, reference_desc=?,
                    segments_json=?, anchor_srt=?, updated_at=?
                WHERE id=?
            ''', (
                clean['title'], clean['year'], clean['imdb'], clean['media_type'],
                clean['season'], clean['episode'], clean['version_label'], clean['edition'],
                clean['author'], clean['notes'], clean['reference_time'], clean['reference_desc'],
                json.dumps(clean['segments']), new_anchors, now, sheet_id,
            ))
        return self.get(sheet_id)

    def get_sheet_anchors(self, sheet_id):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(sheet_id or '')):
            return ''
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT anchor_srt FROM filter_sheets WHERE id = ?', (sheet_id,)).fetchone()
        return str(row['anchor_srt'] or '') if row else ''

    def set_sheet_anchors(self, sheet_id, anchor_srt):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(sheet_id or '')):
            return False
        text = str(anchor_srt or '')[:262144]
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                'UPDATE filter_sheets SET anchor_srt = ?, updated_at = ? WHERE id = ?',
                (text, time.time(), sheet_id),
            )
            return cur.rowcount > 0

    def find_guide_anchors(self, imdb, media_type='movie', season=None, episode=None):
        """Look up saved anchorSrt from the latest matching Content Guide for this title."""
        imdb_clean = str(imdb or '').strip().lower()
        if not re.fullmatch(r'tt\d{7,10}', imdb_clean):
            return ''
        mtype = 'episode' if str(media_type or '').lower() == 'episode' else 'movie'
        with closing(self._connect()) as conn:
            if mtype == 'episode' and season is not None and episode is not None:
                rows = conn.execute(
                    'SELECT guide_json FROM content_guides WHERE LOWER(imdb) = ? AND media_type = ? AND season_number = ? AND episode_number = ? ORDER BY updated_at DESC LIMIT 3',
                    (imdb_clean, mtype, int(season), int(episode)),
                ).fetchall()
            else:
                rows = conn.execute(
                    'SELECT guide_json FROM content_guides WHERE LOWER(imdb) = ? AND media_type = ? ORDER BY updated_at DESC LIMIT 3',
                    (imdb_clean, mtype),
                ).fetchall()
        for r in rows:
            try:
                g = json.loads(r['guide_json'])
                srt = str(g.get('anchorSrt') or '').strip()
                if srt and '-->' in srt:
                    return srt
            except Exception:
                continue
        return ''

    def delete(self, sheet_id):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(sheet_id or '')):
            return False
        with closing(self._connect()) as conn, conn:
            cur = conn.execute('DELETE FROM filter_sheets WHERE id = ?', (sheet_id,))
            return cur.rowcount > 0

    def delete_sheets_for_title(self, imdb, media_type='movie', season=None, episode=None):
        imdb_clean = str(imdb or '').strip().lower()
        if not re.fullmatch(r'tt\d{7,10}', imdb_clean):
            return 0
        mtype = str(media_type or 'movie').strip().lower()
        if mtype not in ('movie', 'episode'):
            return 0
        with closing(self._connect()) as conn, conn:
            if mtype == 'episode' and season is not None and episode is not None:
                cur = conn.execute(
                    'DELETE FROM filter_sheets WHERE LOWER(imdb) = ? AND media_type = ? AND season = ? AND episode = ?',
                    (imdb_clean, mtype, int(season), int(episode)),
                )
            else:
                cur = conn.execute(
                    'DELETE FROM filter_sheets WHERE LOWER(imdb) = ? AND media_type = ?',
                    (imdb_clean, mtype),
                )
            return int(cur.rowcount or 0)

    # --- Canonical AI Content Guides + Revisions + Jobs ---
    def guide_count(self):
        with closing(self._connect()) as conn:
            return int(conn.execute('SELECT COUNT(*) FROM content_guides').fetchone()[0])

    def _guide_summary(self, row, config_names=None):
        data = json.loads(row['guide_json'])
        rows = data.get('rows') or []
        media = data.get('media') or {}
        cnames = list(config_names or [])
        return {
            'id': row['id'],
            'cacheKey': row['cache_key'],
            'imdb': row['imdb'],
            'type': row['media_type'],
            'title': row['title'],
            'releaseYear': row['release_year'],
            'seasonNumber': row['season_number'],
            'episodeNumber': row['episode_number'],
            'episodeTitle': media.get('episodeTitle'),
            'genres': media.get('genres') or [],
            'certification': media.get('certification'),
            'edition': row['edition'],
            'language': row['language'],
            'coverage': row['coverage'],
            'dialogueCoverage': row['dialogue_coverage'],
            'rowCount': len(rows),
            'enabledCount': sum(1 for r in rows if r.get('enabled', True) is not False),
            'verifiedCount': sum(1 for r in rows if r.get('timingStatus') == 'verified'),
            'languageRowCount': sum(1 for r in rows if r.get('isLanguageEvent')),
            'configCount': len(cnames),
            'configNames': cnames,
            'generatedAt': data.get('generatedAt'),
            'updatedAt': row['updated_at'],
        }

    def list_guides(self, imdb=None, media_type=None, query=None):
        clauses, params = [], []
        if imdb:
            clauses.append('imdb = ?')
            params.append(str(imdb).strip().lower())
        if media_type in ('movie', 'episode'):
            clauses.append('media_type = ?')
            params.append(media_type)
        if query:
            like = '%' + str(query).strip().lower() + '%'
            clauses.append('(LOWER(title) LIKE ? OR LOWER(COALESCE(imdb, "")) LIKE ? OR LOWER(COALESCE(edition, "")) LIKE ?)')
            params.extend([like, like, like])
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with closing(self._connect()) as conn:
            rows = conn.execute('SELECT * FROM content_guides' + where + ' ORDER BY updated_at DESC', params).fetchall()
            cfg_rows = conn.execute('SELECT guide_id, name FROM guide_configs ORDER BY created_at ASC').fetchall()
        cfg_map = {}
        for cr in cfg_rows:
            cfg_map.setdefault(cr['guide_id'], []).append(cr['name'])
        return [self._guide_summary(r, config_names=cfg_map.get(r['id'])) for r in rows]

    def get_guide(self, guide_id):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(guide_id or '')):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT * FROM content_guides WHERE id = ?', (guide_id,)).fetchone()
        if not row:
            return None
        guide = json.loads(row['guide_json'])
        guide['cacheKey'] = row['cache_key']
        guide['revisionCount'] = len(self.list_revisions(guide_id))
        guide['configs'] = self.list_configs(guide_id, guide=guide, guide_updated_at=row['updated_at'])
        return guide

    def get_guide_by_cache_key(self, cache_key):
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT * FROM content_guides WHERE cache_key = ?', (cache_key,)).fetchone()
        if not row:
            return None
        guide = json.loads(row['guide_json'])
        guide['cacheKey'] = row['cache_key']
        return guide

    def save_guide(self, cache_key, guide, raw_response=None):
        now = time.time()
        m = guide['media']
        guide_id = guide['id']
        with closing(self._connect()) as conn, conn:
            existing = conn.execute('SELECT id, created_at FROM content_guides WHERE cache_key = ? OR id = ?',
                                    (cache_key, guide_id)).fetchone()
            created = existing['created_at'] if existing else now
            if existing:
                guide_id = existing['id']
                guide = dict(guide, id=guide_id)
            conn.execute('''
                INSERT INTO content_guides (
                    id, cache_key, imdb, media_type, title, release_year, season_number, episode_number,
                    edition, language, coverage, dialogue_coverage, guide_json, raw_response_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    cache_key=excluded.cache_key,
                    imdb=excluded.imdb,
                    media_type=excluded.media_type,
                    title=excluded.title,
                    release_year=excluded.release_year,
                    season_number=excluded.season_number,
                    episode_number=excluded.episode_number,
                    edition=excluded.edition,
                    language=excluded.language,
                    coverage=excluded.coverage,
                    dialogue_coverage=excluded.dialogue_coverage,
                    guide_json=excluded.guide_json,
                    raw_response_json=excluded.raw_response_json,
                    updated_at=excluded.updated_at
            ''', (
                guide_id, cache_key, m.get('imdb'), m.get('type') or 'movie', m['title'],
                m.get('releaseYear'), m.get('seasonNumber'), m.get('episodeNumber'),
                m.get('edition'), m.get('language') or 'en', guide['coverage'],
                guide.get('dialogueCoverage') or 'unavailable',
                json.dumps(guide), json.dumps(raw_response) if raw_response is not None else None,
                created, now,
            ))
        return self.get_guide(guide_id)

    def delete_guide(self, guide_id, delete_sheets=False):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(guide_id or '')):
            return False
        with closing(self._connect()) as conn, conn:
            guide_row = conn.execute(
                'SELECT imdb, media_type, season_number, episode_number FROM content_guides WHERE id = ?',
                (guide_id,),
            ).fetchone()
            if not guide_row:
                return False
            if delete_sheets:
                pub_rows = conn.execute(
                    'SELECT published_sheet_id FROM guide_configs WHERE guide_id = ? AND published_sheet_id IS NOT NULL',
                    (guide_id,),
                ).fetchall()
                for pr in pub_rows:
                    conn.execute('DELETE FROM filter_sheets WHERE id = ?', (pr['published_sheet_id'],))
                imdb_clean = str(guide_row['imdb'] or '').strip().lower()
                mtype = 'episode' if guide_row['media_type'] == 'episode' else 'movie'
                if re.fullmatch(r'tt\d{7,10}', imdb_clean):
                    if mtype == 'episode' and guide_row['season_number'] is not None and guide_row['episode_number'] is not None:
                        conn.execute(
                            'DELETE FROM filter_sheets WHERE LOWER(imdb) = ? AND media_type = ? AND season = ? AND episode = ?',
                            (imdb_clean, mtype, int(guide_row['season_number']), int(guide_row['episode_number'])),
                        )
                    else:
                        conn.execute(
                            'DELETE FROM filter_sheets WHERE LOWER(imdb) = ? AND media_type = ?',
                            (imdb_clean, mtype),
                        )
            conn.execute('DELETE FROM guide_revisions WHERE guide_id = ?', (guide_id,))
            conn.execute('DELETE FROM guide_configs WHERE guide_id = ?', (guide_id,))
            cur = conn.execute('DELETE FROM content_guides WHERE id = ?', (guide_id,))
            return cur.rowcount > 0

    # --- Viewer Configurations (Multiple Age/Family Profiles per Guide) ---
    def _config_to_dict(self, row, guide=None, guide_updated_at=None, existing_sheets=None):
        rules = normalize_config_rules(json.loads(row['rules_json'] or '{}'), preset=row['preset'] or 'custom')
        overrides = json.loads(row['overrides_json'] or '{}')
        pub_id = row['published_sheet_id']
        if pub_id and existing_sheets is not None and pub_id not in existing_sheets:
            pub_id = None
        pub_at = row['published_at']
        latest_change = max(float(row['updated_at'] or 0), float(guide_updated_at or 0))
        if not pub_id or not pub_at:
            sync_status = 'draft'
        elif latest_change > float(pub_at) + 0.5:
            sync_status = 'needs_sync'
        else:
            sync_status = 'synced'

        out = {
            'id': row['id'],
            'guideId': row['guide_id'],
            'name': row['name'],
            'preset': row['preset'],
            'rules': rules,
            'overrides': overrides,
            'publishedSheetId': pub_id,
            'publishedAt': pub_at,
            'mcfUrl': ('/api/filters/%s.mcf' % pub_id) if pub_id else None,
            'syncStatus': sync_status,
            'createdAt': row['created_at'],
            'updatedAt': row['updated_at'],
        }
        if guide is not None:
            g_rows = guide.get('rows') or []
            enabled_rows = [r for r in g_rows if evaluate_row_enabled_for_config(r, out)]
            out['enabledCount'] = len(enabled_rows)
            out['totalRows'] = len(g_rows)
            out['verifiedEnabledCount'] = sum(1 for r in enabled_rows if r.get('timingStatus') == 'verified')
            out['approxEnabledCount'] = sum(1 for r in enabled_rows if r.get('timingStatus') == 'approximate')
            out['untimedEnabledCount'] = sum(1 for r in enabled_rows if r.get('timingStatus') == 'unknown' or r.get('startSeconds') is None)
        return out

    def list_configs(self, guide_id, guide=None, guide_updated_at=None):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                'SELECT * FROM guide_configs WHERE guide_id = ? ORDER BY created_at ASC',
                (guide_id,),
            ).fetchall()
            pub_ids = [r['published_sheet_id'] for r in rows if r['published_sheet_id']]
            existing_sheets = set()
            if pub_ids:
                placeholders = ','.join('?' for _ in pub_ids)
                for sr in conn.execute('SELECT id FROM filter_sheets WHERE id IN (%s)' % placeholders, pub_ids).fetchall():
                    existing_sheets.add(sr['id'])
            if guide_updated_at is None:
                gr = conn.execute('SELECT updated_at FROM content_guides WHERE id = ?', (guide_id,)).fetchone()
                guide_updated_at = gr['updated_at'] if gr else 0
        return [
            self._config_to_dict(r, guide=guide, guide_updated_at=guide_updated_at, existing_sheets=existing_sheets)
            for r in rows
        ]

    def get_config(self, guide_id, config_id, guide=None):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(config_id or '')):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                'SELECT * FROM guide_configs WHERE guide_id = ? AND id = ?',
                (guide_id, config_id),
            ).fetchone()
            if not row:
                return None
            existing_sheets = set()
            if row['published_sheet_id']:
                if conn.execute('SELECT 1 FROM filter_sheets WHERE id = ?', (row['published_sheet_id'],)).fetchone():
                    existing_sheets.add(row['published_sheet_id'])
            gr = conn.execute('SELECT updated_at FROM content_guides WHERE id = ?', (guide_id,)).fetchone()
            guide_updated_at = gr['updated_at'] if gr else 0
        return self._config_to_dict(row, guide=guide, guide_updated_at=guide_updated_at, existing_sheets=existing_sheets)

    def create_config(self, guide_id, name=None, preset='custom', rules=None, overrides=None, duplicate_from=None):
        preset_key = str(preset or 'custom').strip().lower()
        if preset_key not in CONFIG_PRESETS:
            preset_key = 'custom'
        clean_rules = normalize_config_rules(rules, preset=preset_key)
        clean_overrides = {}
        if duplicate_from:
            src = self.get_config(guide_id, duplicate_from)
            if src:
                clean_rules = normalize_config_rules(rules or src['rules'], preset=src['preset'])
                clean_overrides = dict(src['overrides'] or {})
                if not name:
                    name = (src['name'] + ' (Copy)')[:80]
        if isinstance(overrides, dict):
            for k, v in overrides.items():
                clean_overrides[str(k)] = bool(v)
        clean_name = str(name or CONFIG_PRESETS[preset_key]['name']).strip()[:80]
        if not clean_name:
            raise ValueError('Configuration name is required')
        cfg_id = 'cfg_' + uuid.uuid4().hex[:10]
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                INSERT INTO guide_configs (
                    id, guide_id, name, preset, rules_json, overrides_json,
                    published_sheet_id, published_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
            ''', (cfg_id, guide_id, clean_name, preset_key, json.dumps(clean_rules), json.dumps(clean_overrides), now, now))
        return self.get_config(guide_id, cfg_id)

    def update_config(self, guide_id, config_id, name=None, rules=None, overrides_patch=None, reset_overrides=False):
        cur = self.get_config(guide_id, config_id)
        if not cur:
            return None
        new_name = str(name).strip()[:80] if name is not None else cur['name']
        if not new_name:
            raise ValueError('Configuration name cannot be empty')
        new_rules = normalize_config_rules(rules, preset=cur['preset']) if rules is not None else cur['rules']
        new_overrides = {} if reset_overrides else dict(cur['overrides'] or {})
        if isinstance(overrides_patch, dict):
            for k, v in overrides_patch.items():
                if v is None:
                    new_overrides.pop(str(k), None)
                else:
                    new_overrides[str(k)] = bool(v)
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                UPDATE guide_configs SET name=?, rules_json=?, overrides_json=?, updated_at=?
                WHERE guide_id=? AND id=?
            ''', (new_name, json.dumps(new_rules), json.dumps(new_overrides), now, guide_id, config_id))
        return self.get_config(guide_id, config_id)

    def mark_config_published(self, guide_id, config_id, sheet_id):
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                UPDATE guide_configs SET published_sheet_id=?, published_at=?
                WHERE guide_id=? AND id=?
            ''', (sheet_id, now, guide_id, config_id))
        return self.get_config(guide_id, config_id)

    def delete_config(self, guide_id, config_id, delete_sheet=False):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(config_id or '')):
            return False
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                'SELECT published_sheet_id FROM guide_configs WHERE guide_id = ? AND id = ?',
                (guide_id, config_id),
            ).fetchone()
            if not row:
                return False
            if delete_sheet and row['published_sheet_id']:
                conn.execute('DELETE FROM filter_sheets WHERE id = ?', (row['published_sheet_id'],))
            cur = conn.execute('DELETE FROM guide_configs WHERE guide_id = ? AND id = ?', (guide_id, config_id))
            return cur.rowcount > 0

    def list_revisions(self, guide_id):
        with closing(self._connect()) as conn:
            rows = conn.execute('SELECT * FROM guide_revisions WHERE guide_id = ? ORDER BY updated_at ASC', (guide_id,)).fetchall()
        return [
            {
                'guide_id': r['guide_id'],
                'event_id': r['event_id'],
                'patch': json.loads(r['patch_json']),
                'deleted': bool(r['deleted']),
                'author': r['author'],
                'updated_at': r['updated_at'],
            }
            for r in rows
        ]

    def save_revision(self, guide_id, event_id, patch, deleted=False, author='Parent'):
        now = time.time()
        with closing(self._connect()) as conn, conn:
            prev = conn.execute(
                'SELECT patch_json FROM guide_revisions WHERE guide_id = ? AND event_id = ?',
                (guide_id, event_id),
            ).fetchone()
            merged_patch = {}
            if prev and prev['patch_json']:
                try:
                    merged_patch = json.loads(prev['patch_json']) or {}
                except Exception:
                    merged_patch = {}
            merged_patch.update(patch or {})
            conn.execute('''
                INSERT INTO guide_revisions (guide_id, event_id, patch_json, deleted, author, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guide_id, event_id) DO UPDATE SET
                    patch_json=excluded.patch_json,
                    deleted=excluded.deleted,
                    author=excluded.author,
                    updated_at=excluded.updated_at
            ''', (guide_id, event_id, json.dumps(merged_patch), 1 if deleted else 0, str(author or 'Parent')[:80], now))

    def save_revisions_batch(self, guide_id, event_ids, patch, author='Parent'):
        now = time.time()
        clean_author = str(author or 'Parent')[:80]
        with closing(self._connect()) as conn, conn:
            for eid in event_ids or []:
                prev = conn.execute(
                    'SELECT patch_json, deleted FROM guide_revisions WHERE guide_id = ? AND event_id = ?',
                    (guide_id, eid),
                ).fetchone()
                merged_patch = {}
                prev_deleted = 0
                if prev:
                    prev_deleted = int(prev['deleted'] or 0)
                    if prev['patch_json']:
                        try:
                            merged_patch = json.loads(prev['patch_json']) or {}
                        except Exception:
                            merged_patch = {}
                merged_patch.update(patch or {})
                conn.execute('''
                    INSERT INTO guide_revisions (guide_id, event_id, patch_json, deleted, author, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guide_id, event_id) DO UPDATE SET
                        patch_json=excluded.patch_json,
                        deleted=excluded.deleted,
                        author=excluded.author,
                        updated_at=excluded.updated_at
                ''', (guide_id, eid, json.dumps(merged_patch), prev_deleted, clean_author, now))

    # --- Async Jobs ---
    def _job_to_dict(self, row):
        return {
            'id': row['id'],
            'cacheKey': row['cache_key'],
            'status': row['status'],
            'stage': row['stage'],
            'stageLabel': row['stage_label'],
            'guideId': row['guide_id'],
            'errorCode': row['error_code'],
            'errorMessage': row['error_message'],
            'candidates': json.loads(row['candidates_json']) if row['candidates_json'] else [],
            'cancelled': bool(row['cancelled']),
            'createdAt': row['created_at'],
            'updatedAt': row['updated_at'],
        }

    def create_job(self, job_id, cache_key, request_payload, status='running', stage='queued',
                   stage_label='Queued', guide_id=None):
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                INSERT INTO guide_jobs (
                    id, cache_key, status, stage, stage_label, request_json, guide_id,
                    error_code, error_message, candidates_json, cancelled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, ?, ?)
            ''', (job_id, cache_key, status, stage, stage_label, json.dumps(request_payload), guide_id, now, now))
        return self.get_job(job_id)

    def get_job(self, job_id):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(job_id or '')):
            return None
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT * FROM guide_jobs WHERE id = ?', (job_id,)).fetchone()
        return self._job_to_dict(row) if row else None

    def update_job(self, job_id, cache_key=None, status=None, stage=None, stage_label=None,
                   guide_id=None, error_code=None, error_message=None, candidates=None):
        sets, params = ['updated_at=?'], [time.time()]
        if cache_key is not None:
            sets.append('cache_key=?'); params.append(cache_key)
        if status is not None:
            sets.append('status=?'); params.append(status)
        if stage is not None:
            sets.append('stage=?'); params.append(stage)
        if stage_label is not None:
            sets.append('stage_label=?'); params.append(stage_label)
        if guide_id is not None:
            sets.append('guide_id=?'); params.append(guide_id)
        if error_code is not None:
            sets.append('error_code=?'); params.append(error_code)
        if error_message is not None:
            sets.append('error_message=?'); params.append(error_message)
        if candidates is not None:
            sets.append('candidates_json=?'); params.append(json.dumps(candidates))
        params.append(job_id)
        with closing(self._connect()) as conn, conn:
            conn.execute('UPDATE guide_jobs SET ' + ', '.join(sets) + ' WHERE id=?', params)
        return self.get_job(job_id)

    def mark_job_cancelled(self, job_id):
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE guide_jobs SET cancelled=1, status='cancelled', stage='cancelled', stage_label='Cancelled', updated_at=? "
                "WHERE id=? AND status IN ('running', 'queued')",
                (time.time(), job_id),
            )
            return cur.rowcount > 0
