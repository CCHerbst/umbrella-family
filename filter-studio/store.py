"""Thread-safe SQLite storage for Filter Studio (Railway Volume friendly)."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

from formats import (
    MAX_SECONDS,
    TITANIC_STARTER,
    TITANIC_TEEN_STARTER,
    VALID_ACTIONS,
    normalize_categories,
    normalize_intensity,
    parse_clock,
)


def validate_sheet(payload):
    """Validate and normalize a filter sheet payload (supports age-group versions & 5-level intensity)."""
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
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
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
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            ''')
            cols = {row['name'] for row in conn.execute('PRAGMA table_info(filter_sheets)').fetchall()}
            if 'version_label' not in cols:
                conn.execute("ALTER TABLE filter_sheets ADD COLUMN version_label TEXT NOT NULL DEFAULT 'Standard'")
            conn.execute('CREATE INDEX IF NOT EXISTS idx_sheets_imdb ON filter_sheets(imdb, media_type, season, episode)')

    def _seed_if_empty(self):
        with closing(self._connect()) as conn:
            count = conn.execute('SELECT COUNT(*) FROM filter_sheets').fetchone()[0]
        if count == 0:
            self.create(TITANIC_TEEN_STARTER)
            self.create(TITANIC_STARTER)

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
        enabled_count = sum(1 for s in segments if s.get('enabled', True))
        skip_count = sum(1 for s in segments if s.get('enabled', True) and s.get('action') != 'mute')
        mute_count = sum(1 for s in segments if s.get('enabled', True) and s.get('action') == 'mute')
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
            'segment_count': enabled_count,
            'total_rows': len(segments),
            'skip_count': skip_count,
            'mute_count': mute_count,
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'mcf_url': '/api/filters/%s.mcf' % row['id'],
            'edl_url': '/api/filters/%s.edl' % row['id'],
            'skp_url': '/api/filters/%s.skp' % row['id'],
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

    def create(self, payload):
        clean = validate_sheet(payload)
        sheet_id = uuid.uuid4().hex[:12]
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                INSERT INTO filter_sheets (
                    id, title, year, imdb, media_type, season, episode, version_label,
                    edition, author, notes, reference_time, reference_desc,
                    segments_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                sheet_id, clean['title'], clean['year'], clean['imdb'], clean['media_type'],
                clean['season'], clean['episode'], clean['version_label'], clean['edition'],
                clean['author'], clean['notes'], clean['reference_time'], clean['reference_desc'],
                json.dumps(clean['segments']), now, now,
            ))
        return self.get(sheet_id)

    def update(self, sheet_id, payload):
        if not self.get(sheet_id):
            return None
        clean = validate_sheet(payload)
        now = time.time()
        with closing(self._connect()) as conn, conn:
            conn.execute('''
                UPDATE filter_sheets SET
                    title=?, year=?, imdb=?, media_type=?, season=?, episode=?, version_label=?,
                    edition=?, author=?, notes=?, reference_time=?, reference_desc=?,
                    segments_json=?, updated_at=?
                WHERE id=?
            ''', (
                clean['title'], clean['year'], clean['imdb'], clean['media_type'],
                clean['season'], clean['episode'], clean['version_label'], clean['edition'],
                clean['author'], clean['notes'], clean['reference_time'], clean['reference_desc'],
                json.dumps(clean['segments']), now, sheet_id,
            ))
        return self.get(sheet_id)

    def delete(self, sheet_id):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', str(sheet_id or '')):
            return False
        with closing(self._connect()) as conn, conn:
            cur = conn.execute('DELETE FROM filter_sheets WHERE id = ?', (sheet_id,))
            return cur.rowcount > 0
